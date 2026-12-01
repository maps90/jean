from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from aiohttp import web
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from jean.agent_options import build_agent_options, build_can_use_tool
from jean.approval.gate import ApprovalGate
from jean.config import Settings
from jean.db.postgres import PostgresStore
from jean.gateway.app import Gateway, register
from jean.health import ErrorOnlyAccessLogger, make_health_app
from jean.kb.gateway import http_gateway
from jean.kb.mcp import build_kb_mcp
from jean.kb.store import DriveKnowledgeBase
from jean.maintenance.cleanup import CleanupScheduler
from jean.metrics.prometheus import PrometheusMetrics
from jean.persona.extract import load_soul_data
from jean.persona.identity import load_identity
from jean.persona.model import SoulData
from jean.plugins.git_resolver import GitMarketplaceResolver
from jean.plugins.manifest import load_mcp_config, load_plugin_manifest
from jean.plugins.mcp_client import start_clients
from jean.plugins.mcp_config import remote_servers, stdio_servers, take_over_plugin_mcp
from jean.plugins.mcp_proxy import build_proxy_servers
from jean.plugins.requester_headers import Requester, servers_for, split_per_requester
from jean.ports import (
    ChatSurface,
    MaintenanceStore,
    MetricsSink,
    SessionStore,
    TranscriptStore,
)
from jean.schedule.mcp import build_schedule_mcp
from jean.schedule.runner import ScheduleRunner
from jean.session.manager import SessionManager
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts
from jean.slack.client import SlackSurface
from jean.slack.mcp import build_slack_mcp

logger = logging.getLogger("jean.server")

# What JeanSession calls to build a client's options:
# (resume, permission_mode, *, requester=<Requester the per-requester MCP servers serve>).
OptionsFactory = Callable[..., ClaudeAgentOptions]

# How long a Slack user's email is trusted before it is looked up again. Long enough
# that a busy thread does not call users.info per message; short enough that a
# changed or deactivated profile stops being used within the hour.
_EMAIL_CACHE_SECONDS = 3600.0


def build_requester_for(
    chat: ChatSurface,
) -> Callable[[str | None], Awaitable[Requester | None]]:
    """Slack user id -> the Requester that per-requester MCP servers are told about.

    None -- and so no per-requester server that turn -- when there is no author. A
    failed or empty email lookup still yields the Requester, with email None: the
    server knows who is asking by id and decides what that is worth. A failed lookup
    is logged and not cached, so the next message retries."""
    cache: dict[str, tuple[float, str | None]] = {}

    async def requester_for(author_id: str | None) -> Requester | None:
        if not author_id:
            return None
        hit = cache.get(author_id)
        if hit is not None and time.monotonic() - hit[0] < _EMAIL_CACHE_SECONDS:
            return Requester(author_id, hit[1])
        try:
            info = await chat.user_info(author_id)
        except Exception as exc:
            logger.warning("requester email lookup failed for %s: %s", author_id, exc)
            return Requester(author_id, None)
        email = (info.get("email") or "").strip().lower() or None
        if email is None:
            logger.warning("no email on Slack profile %s (users:read.email?)", author_id)
        cache[author_id] = (time.monotonic(), email)
        return Requester(author_id, email)

    return requester_for


class _Store(SessionStore, TranscriptStore, MaintenanceStore, Protocol):
    """The one adapter (PostgresStore in production; FakeStore in tests)
    that structurally satisfies all three ports at once, so it can be passed
    as all three without a cast."""


@dataclass
class _SoulCell:
    """Mutable holder so `soul_provider` always reflects the latest loaded
    SoulData (a seam for a future hot-reload command; v1 loads it once)."""

    soul: SoulData


def build_local_transcripts(settings: Settings) -> LocalTranscripts:
    """`cwd` MUST equal the `cwd` build_agent_options hands the CLI
    (settings.home / "workspaces", see agent_options.py) -- LocalTranscripts
    derives the CLI's on-disk project directory by slugifying it, and a
    mismatch here makes transcript hydration silently look in the wrong
    directory (see JeanSession._archive's warning log)."""
    return LocalTranscripts(cli_home=Path.home(), cwd=settings.home / "workspaces")


def build_session_factory(
    *,
    settings: Settings,
    store: _Store,
    chat: ChatSurface,
    options_factory_for: Callable[[str, str], OptionsFactory],
    client_factory: Callable[..., Any],
    local_transcripts: LocalTranscripts,
    # Reports whether a thread has an approval outstanding, so the slow-turn notice
    # can say "waiting on an approval" rather than "still working". Optional: a
    # caller without a gate gets the honest default of "nothing pending".
    approval_pending_for: Callable[[str, str], bool] = lambda _c, _t: False,
    metrics: MetricsSink | None = None,
    # None unless a remote MCP server's headers name the requester (see
    # plugins/requester_headers.py). Left None, no Slack lookup ever happens.
    requester_for: Callable[[str | None], Awaitable[Requester | None]] | None = None,
) -> Callable[[str, str], JeanSession]:
    """`store` is handed to JeanSession as both `store=` and `transcripts=`:
    PostgresStore satisfies SessionStore and TranscriptStore structurally, so
    one object serves both roles.

    The options factory is built PER SESSION (`options_factory_for`), not once
    for the process: it closes over the SDK's permission hook, which must know
    which Slack thread to ask for approval in (see run()).
    """

    def session_factory(channel: str, thread_ts: str) -> JeanSession:
        return JeanSession(
            channel,
            thread_ts,
            store=store,
            chat=chat,
            options_factory=options_factory_for(channel, thread_ts),
            client_factory=client_factory,
            transcripts=store,
            local=local_transcripts,
            max_transcript_bytes=settings.transcript_max_mb * 1024 * 1024,
            settle_timeout=settings.settle_timeout,
            settle_interval=settings.settle_interval,
            settle_quiet=settings.settle_quiet,
            slow_turn_seconds=settings.slow_turn_seconds,
            approval_pending=lambda: approval_pending_for(channel, thread_ts),
            metrics=metrics,
            requester_for=requester_for,
        )

    return session_factory


def build_cleanup_scheduler(store: MaintenanceStore, settings: Settings) -> CleanupScheduler:
    """Sessions and approvals expire on separate windows -- a thread's memory
    going stale and an audit record aging out are different concerns."""
    return CleanupScheduler(
        store,
        session_retention_seconds=settings.session_retention_days * 86400,
        approval_retention_seconds=settings.approval_retention_days * 86400,
        interval_seconds=settings.cleanup_interval_hours * 3600,
    )


async def run() -> None:
    settings = Settings.load()
    settings.home.mkdir(parents=True, exist_ok=True)
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    (settings.home / "workspaces").mkdir(parents=True, exist_ok=True)

    store = await PostgresStore.connect(
        settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        schema=settings.db_schema,
    )

    persona_text = load_identity(settings.identity_path)
    cell = _SoulCell(soul=await load_soul_data(settings))
    soul_provider = lambda: cell.soul  # noqa: E731

    # Say out loud whether channel scoping is actually protecting anything. An empty
    # `allowed_channels` means unrestricted (gateway/engagement.decide fails open --
    # an unwritten section and a section listing nothing are indistinguishable, and
    # failing closed would silence jean everywhere on upgrade). But soul.md tells its
    # readers the restriction exists, so an operator must be able to see from the
    # boot log which of the two they have.
    _channels = soul_provider().allowed_channels
    if _channels:
        logger.info(
            "channel scoping ACTIVE: %d allowed channel(s); elsewhere only the manager engages",
            len(_channels),
        )
    else:
        logger.warning(
            "channel scoping INACTIVE: soul.md lists no allowed channels, so jean engages "
            "in ANY channel it is invited to. Add an '## Allowed channels' section with "
            "'- <#CHANNELID>' entries to restrict it."
        )

    app = AsyncApp(token=settings.slack_bot_token)
    auth = await app.client.auth_test()
    bot_id = auth["user_id"]

    chat = SlackSurface(app.client)

    async def post_blocks(channel: str, thread_ts: str, text: str, blocks: list[dict]) -> str:
        resp = await app.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=text, blocks=blocks
        )
        return resp["ts"]

    async def update_blocks(channel: str, ts: str, text: str, blocks: list[dict]) -> None:
        await app.client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks)

    def manager_of() -> str | None:
        manager = soul_provider().manager
        return manager.user_id if manager else None

    gate = ApprovalGate(
        post_blocks,
        store,
        update_blocks=update_blocks,
        approvers_provider=lambda: soul_provider().approvers,
        manager_provider=manager_of,
        timeout_seconds=settings.approval_ttl,
        env_approvers=settings.approvers,
        thread_grant_seconds=settings.thread_grant_hours * 3600,
    )
    if not soul_provider().approvers and not settings.approvers and manager_of() is None:
        # Every approval will fail closed until this is fixed -- say so at boot
        # rather than at the first tool call a human is waiting on.
        logger.error(
            "no approvers configured: %s names no approver and no manager, and JEAN_APPROVERS "
            "is unset. jean will refuse every action that needs approval.",
            settings.identity_path,
        )

    extra_mcp = load_mcp_config(settings.mcp_config_path)
    resolver = GitMarketplaceResolver(
        token=settings.marketplace_token, cache_dir=settings.marketplace_cache_dir
    )
    plugins = await resolver.resolve(load_plugin_manifest(settings.plugins_path))

    # One registry per worker, constructed here and injected -- never
    # prometheus_client's module-level default (see metrics/prometheus.py).
    # The `agent` label defaults to db_schema, which is already how two agents
    # sharing one database tell their rows apart.
    metrics = PrometheusMetrics(agent=settings.metrics_agent or settings.db_schema)

    # /metrics rides on the health port: no extra Service, listener, or probe
    # surface, and the scrape never touches Postgres.
    health_app = make_health_app(ready_check=store.ping, render_metrics=metrics.render)
    # Probe traffic is constant and uninteresting; log only 4xx/5xx (see
    # ErrorOnlyAccessLogger) so it does not bury everything else.
    runner = web.AppRunner(health_app, access_log_class=ErrorOnlyAccessLogger)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", settings.health_port)
    await site.start()
    logger.info("jean health server listening on :%d", settings.health_port)

    # Run every stdio MCP server ONCE, here, for the whole worker -- and re-expose
    # their tools in-process (mcp_proxy) so the CLI never spawns any of its own.
    #
    # stdio transport *is* a child process, so a per-session ClaudeSDKClient cannot
    # share one: the CLI used to fork a full set (kubernetes + grafana +
    # elasticsearch, ~250 MB) for every Slack thread. Two live threads plus their
    # CLI children pinned the pod against its 1 GiB limit, and the next thread's
    # CLI then stalled in memory reclaim and never answered the SDK's `initialize`
    # -- surfacing as "Control request timeout: initialize". A hang, not a crash:
    # nothing was OOM-killed, the cgroup was simply full.
    #
    # This doubles as the preflight: the CLI never reports whether a server it
    # spawned came up (its init message calls them all "pending" and carries none
    # of their tools), so connecting here is what makes a broken server visible in
    # the log -- and now the connection that proved it works is the one every
    # thread uses.
    #
    # Placement is deliberate: *after* the health server binds, so a slow cold
    # `npx` cannot stall the liveness probe into killing the pod, and *before*
    # Slack connects, so no thread starts against a server that is still coming up.
    mcp_clients = await start_clients(stdio_servers(extra_mcp, plugins))
    # Read the plugins' http servers BEFORE the takeover renames the files they are
    # declared in. `remote_servers` can still read a renamed config (_mcp_json looks
    # for both names), but depending on that would be a trap for the next reader.
    remote = remote_servers(extra_mcp, plugins)
    # Servers whose headers name the Slack author get them filled per turn, at
    # connect; the rest keep the headers they were configured with.
    remote, per_requester = split_per_requester(remote)
    take_over_plugin_mcp(plugins)
    mcp_servers = {**build_proxy_servers(mcp_clients), **remote}

    # One KB server for every session: its tools do not depend on the thread.
    kb_server, kb_tool_names = None, None
    if settings.kb_folder_id and settings.kb_gateway_url and settings.kb_gateway_token:
        kb = DriveKnowledgeBase(
            http_gateway(settings.kb_gateway_url, settings.kb_gateway_token), settings.kb_folder_id
        )
        kb_server, kb_tool_names, _kb_tools = build_kb_mcp(kb)
        logger.info("knowledge base: enabled (folder %s)", settings.kb_folder_id)

    def options_factory_for(channel: str, thread_ts: str) -> OptionsFactory:
        # Everything the MCP tools and the permission hook need to know which
        # Slack thread they act in is bound HERE, per session -- never read from
        # a process-wide slot at call time. Both the reply tools and the approval
        # hook fire lazily, long after the turn began (the hook can wait on a
        # human for up to approval_ttl); a shared routing slot would let another
        # thread's turn repoint it in between, sending this thread's reply -- or
        # its approval request -- into the wrong thread. The channel/thread are
        # known here, so close over them. A per-session Slack server is cheap:
        # in-process closures, not a child process.
        can_use_tool = build_can_use_tool(gate, channel=channel, thread_ts=thread_ts)
        slack_server, slack_tool_names, _tools = build_slack_mcp(
            chat,
            gate,
            channel=channel,
            thread_ts=thread_ts,
            # Under the agent's cwd, so its own file tools can open what it downloads.
            download_dir=str(settings.home / "workspaces" / "slack-files"),
        )
        # Bound per session for the same reason as the Slack server: a schedule
        # must be created in the thread that asked for it, and a shared routing
        # slot would let a slow turn on one thread write into another.
        schedule_server, schedule_tool_names, _sched_tools = build_schedule_mcp(
            store, gate, channel=channel, thread_ts=thread_ts
        )

        def options_factory(
            resume: str | None, permission_mode: str | None, requester: Requester | None = None
        ) -> ClaudeAgentOptions:
            acting_as = servers_for(requester, per_requester)
            return build_agent_options(
                persona_text=persona_text,
                agent_name=soul_provider().identity.name,
                slack_server=slack_server,
                slack_tool_names=slack_tool_names,
                schedule_server=schedule_server,
                schedule_tool_names=schedule_tool_names,
                kb_server=kb_server,
                kb_tool_names=kb_tool_names,
                mcp_servers={**mcp_servers, **acting_as},
                plugins=plugins,
                settings=settings,
                resume=resume,
                permission_mode=permission_mode,
                can_use_tool=can_use_tool,
            )

        return options_factory

    local_transcripts = build_local_transcripts(settings)
    session_factory = build_session_factory(
        settings=settings,
        store=store,
        chat=chat,
        options_factory_for=options_factory_for,
        client_factory=ClaudeSDKClient,
        local_transcripts=local_transcripts,
        approval_pending_for=gate.pending_for,
        metrics=metrics,
        requester_for=build_requester_for(chat) if per_requester else None,
    )

    manager = SessionManager(
        session_factory=session_factory,
        lock=store,
        idle_seconds=settings.idle_minutes * 60,
    )

    gw = Gateway(
        store=store,
        manager=manager,
        gate=gate,
        bot_id=bot_id,
        soul_provider=soul_provider,
        chat=chat,
    )
    register(app, gw)

    tasks = [
        AsyncSocketModeHandler(app, settings.slack_app_token).start_async(),
        manager.run_sweeper(),
    ]
    if settings.cleanup_enabled:
        scheduler = build_cleanup_scheduler(store, settings)
        tasks.append(scheduler.run())

    # Named schedule_runner, not runner: `runner` is already the aiohttp web
    # runner and the finally block below calls runner.cleanup().
    schedule_runner = ScheduleRunner(
        store,
        manager.handle,
        grace_seconds=settings.schedule_grace_seconds,
        poll_seconds=settings.schedule_poll_seconds,
        metrics=metrics,
    )
    tasks.append(schedule_runner.run())

    try:
        await asyncio.gather(*tasks)
    finally:
        # The MCP servers are jean's children now, so jean is what reaps them --
        # nothing else will, and a stray npx child would outlive the pod's grace
        # period and be SIGKILLed.
        for client in mcp_clients:
            await client.close()
        await runner.cleanup()
        await store.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
