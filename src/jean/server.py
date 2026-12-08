from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from aiohttp import web
from claude_agent_sdk import ClaudeSDKClient
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from jean.approval.gate import ApprovalGate
from jean.config import Settings
from jean.db.postgres import PostgresStore
from jean.gateway.app import Gateway, register
from jean.gateway.authorship import BotFilter
from jean.gateway.watch import WatchRule
from jean.health import ErrorOnlyAccessLogger, make_health_app
from jean.maintenance.cleanup import CleanupScheduler
from jean.metrics.prometheus import PrometheusMetrics
from jean.persona.extract import load_soul_data
from jean.persona.identity import load_identity
from jean.persona.model import SoulData
from jean.plugins.mcp_http import keep_fresh
from jean.ports import (
    ChatSurface,
    MaintenanceStore,
    MetricsSink,
    SessionStore,
    TranscriptStore,
)
from jean.runtime import AgentRuntime, OptionsFactory
from jean.sandbox.policy import build_sandbox
from jean.schedule.runner import ScheduleRunner
from jean.session.manager import SessionManager
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts
from jean.shutdown import drain
from jean.slack.client import SlackSurface
from jean.slack.message_text import message_text

logger = logging.getLogger("jean.server")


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
    take_refused_for: Callable[[str, str], list[str]] = lambda _c, _t: [],
    metrics: MetricsSink | None = None,
    kb_hint: Callable[[str], Awaitable[str | None]] | None = None,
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
            take_refused=lambda: take_refused_for(channel, thread_ts),
            metrics=metrics,
            kb_hint=kb_hint,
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
    # As a container's PID 1 the process gets no default SIGTERM action: unhandled,
    # it is ignored until the kill timeout, and every running turn dies with it.
    stop = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)

    settings = Settings.load()
    sandbox = build_sandbox(settings)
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

    # Placement is deliberate: *after* the health server binds, so a slow cold `npx`
    # cannot stall the liveness probe into killing the pod, and *before* Slack connects,
    # so no thread starts against a server that is still coming up.
    runtime = await AgentRuntime.start(settings, sandbox=sandbox, persona_text=persona_text)

    def options_factory_for(channel: str, thread_ts: str) -> OptionsFactory:
        return runtime.options_factory_for(
            channel,
            thread_ts,
            chat=chat,
            gate=gate,
            schedules=store,
            agent_name=lambda: soul_provider().identity.name,
        )

    local_transcripts = build_local_transcripts(settings)
    session_factory = build_session_factory(
        settings=settings,
        store=store,
        chat=chat,
        options_factory_for=options_factory_for,
        client_factory=ClaudeSDKClient,
        local_transcripts=local_transcripts,
        approval_pending_for=gate.pending_for,
        take_refused_for=gate.take_refused,
        metrics=metrics,
        kb_hint=runtime.kb_lookup,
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
        stopper=store.publish_stop,
        lock_seconds=settings.lock_hours * 3600,
    )
    watch = WatchRule(
        channels=frozenset(settings.watch_channels), bot_ids=frozenset(settings.watch_bot_ids)
    )
    if watch.channels or watch.bot_ids:
        logger.info(
            "watching %s for posts from %s%s",
            sorted(watch.channels),
            sorted(watch.bot_ids),
            "" if watch.channels and watch.bot_ids else " (inert: set both lists)",
        )
    register(
        app,
        gw,
        from_bot=BotFilter(chat.is_bot_user).from_bot,
        watch=watch,
        render=message_text,
    )

    socket = AsyncSocketModeHandler(app, settings.slack_app_token)
    loops = [
        socket.start_async(),
        manager.run_sweeper(),
        keep_fresh(runtime.http_clients),
        store.listen_stops(manager.cancel_thread),
    ]
    if settings.cleanup_enabled:
        scheduler = build_cleanup_scheduler(store, settings)
        loops.append(scheduler.run())

    # Named schedule_runner, not runner: `runner` is already the aiohttp web
    # runner and the finally block below calls runner.cleanup().
    schedule_runner = ScheduleRunner(
        store,
        manager.handle,
        grace_seconds=settings.schedule_grace_seconds,
        poll_seconds=settings.schedule_poll_seconds,
        metrics=metrics,
    )
    loops.append(schedule_runner.run())

    try:
        tasks = [asyncio.ensure_future(loop) for loop in loops]
        stopped = asyncio.ensure_future(stop.wait())
        done, _ = await asyncio.wait([*tasks, stopped], return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()  # a loop that died takes the process down, as it should
        await drain(
            stop_intake=socket.close_async,
            schedules=schedule_runner,
            gate=gate,
            manager=manager,
            notify=chat.reply,
            grace_seconds=settings.shutdown_grace_seconds,
        )
        for task in tasks:
            task.cancel()
    finally:
        await runtime.close()
        await runner.cleanup()
        await store.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
