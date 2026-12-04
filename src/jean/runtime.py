"""Builds the agent: its plugins, MCP servers, sandbox and per-thread options.

Shared by the server and by release_check, so that what gets checked before a release is
the same construction that serves Slack.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions

from jean.agent_options import build_agent_options, build_can_use_tool
from jean.approval.gate import ApprovalGate
from jean.config import Settings
from jean.kb.gateway import http_gateway
from jean.kb.hints import kb_hint
from jean.kb.mcp import build_kb_mcp
from jean.kb.store import DriveKnowledgeBase
from jean.plugins.git_resolver import GitMarketplaceResolver
from jean.plugins.manifest import load_mcp_config, load_plugin_manifest
from jean.plugins.mcp_client import McpClient, start_clients
from jean.plugins.mcp_config import remote_servers, stdio_servers, take_over_plugin_mcp
from jean.plugins.mcp_http import HttpMcpClient, split_remote
from jean.plugins.mcp_proxy import build_proxy_servers
from jean.ports import ChatSurface, ResolvedPlugin, ScheduleStore
from jean.sandbox.policy import Sandbox, agent_dirs, workspaces
from jean.schedule.mcp import build_schedule_mcp
from jean.slack.mcp import build_slack_mcp
from jean.usage import build_usage_mcp

logger = logging.getLogger("jean.server")

# What JeanSession calls to build a client's options: (resume, permission_mode).
OptionsFactory = Callable[[str | None, str | None], ClaudeAgentOptions]


@dataclass
class AgentRuntime:
    settings: Settings
    sandbox: Sandbox | None
    mcp_clients: list[McpClient]
    http_clients: list[HttpMcpClient]
    # Every MCP server the configuration names, connected or not.
    expected_servers: list[str]
    _persona_text: str
    _plugins: list[ResolvedPlugin]
    _fixed_servers: dict[str, Any]
    kb_lookup: Callable[[str], Awaitable[str | None]] | None = None
    _kb_server: Any = None
    _kb_tool_names: list[str] | None = None

    @classmethod
    async def start(
        cls, settings: Settings, *, sandbox: Sandbox | None, persona_text: str
    ) -> AgentRuntime:
        extra_mcp = load_mcp_config(settings.mcp_config_path)
        resolver = GitMarketplaceResolver(
            token=settings.marketplace_token, cache_dir=settings.marketplace_cache_dir
        )
        plugins = await resolver.resolve(load_plugin_manifest(settings.plugins_path))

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
        mcp_clients = await start_clients(stdio_servers(extra_mcp, plugins))
        # Read the plugins' http servers BEFORE the takeover renames the files they are
        # declared in. `remote_servers` can still read a renamed config (_mcp_json looks
        # for both names), but depending on that would be a trap for the next reader.
        remote = remote_servers(extra_mcp, plugins)
        take_over_plugin_mcp(plugins)
        # Remote servers are called from here too, so their tokens stay in this process.
        http_clients, legacy_remote = split_remote(remote)
        await asyncio.gather(*(client.refresh() for client in http_clients))
        fixed_servers = {**build_proxy_servers(mcp_clients), **legacy_remote}
        if settings.claude_code_oauth_token and not settings.anthropic_api_key:
            fixed_servers["jean_usage"], _usage_tool = build_usage_mcp(
                settings.claude_code_oauth_token, settings.soul_parse_model
            )

        # One KB server for every session: its tools do not depend on the thread.
        kb_server, kb_tool_names, kb_lookup = None, None, None
        if settings.kb_folder_id and settings.kb_gateway_url and settings.kb_gateway_token:
            kb = DriveKnowledgeBase(
                http_gateway(settings.kb_gateway_url, settings.kb_gateway_token),
                settings.kb_folder_id,
            )
            kb_server, kb_tool_names, _kb_tools = build_kb_mcp(kb)
            kb_lookup = kb_hint(kb)
            logger.info("knowledge base: enabled (folder %s)", settings.kb_folder_id)

        return cls(
            settings=settings,
            sandbox=sandbox,
            mcp_clients=mcp_clients,
            http_clients=http_clients,
            expected_servers=[*stdio_servers(extra_mcp, plugins), *remote],
            _persona_text=persona_text,
            _plugins=plugins,
            _fixed_servers=fixed_servers,
            kb_lookup=kb_lookup,
            _kb_server=kb_server,
            _kb_tool_names=kb_tool_names,
        )

    @property
    def connected_servers(self) -> list[str]:
        return [c.name for c in self.mcp_clients] + [c.name for c in self.http_clients if c.tools]

    async def close(self) -> None:
        """jean started the stdio servers, so jean reaps them: nothing else will, and a
        stray child would outlive the pod's grace period and be SIGKILLed."""
        for client in self.mcp_clients:
            await client.close()

    def options_factory_for(
        self,
        channel: str,
        thread_ts: str,
        *,
        chat: ChatSurface,
        gate: ApprovalGate,
        schedules: ScheduleStore,
        agent_name: Callable[[], str],
    ) -> OptionsFactory:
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
            download_dir=str(workspaces(self.settings) / "slack-files"),
            upload_dirs=agent_dirs(self.settings),
        )
        # Bound per session for the same reason as the Slack server: a schedule
        # must be created in the thread that asked for it, and a shared routing
        # slot would let a slow turn on one thread write into another.
        schedule_server, schedule_tool_names, _sched_tools = build_schedule_mcp(
            schedules, gate, channel=channel, thread_ts=thread_ts
        )

        def options_factory(resume: str | None, permission_mode: str | None) -> ClaudeAgentOptions:
            return build_agent_options(
                persona_text=self._persona_text,
                agent_name=agent_name(),
                slack_server=slack_server,
                slack_tool_names=slack_tool_names,
                schedule_server=schedule_server,
                schedule_tool_names=schedule_tool_names,
                kb_server=self._kb_server,
                kb_tool_names=self._kb_tool_names,
                # Rebuilt per connect: a remote server's tools can change (keep_fresh).
                mcp_servers={**self._fixed_servers, **build_proxy_servers(self.http_clients)},
                sandbox=self.sandbox,
                plugins=self._plugins,
                settings=self.settings,
                resume=resume,
                permission_mode=permission_mode,
                can_use_tool=can_use_tool,
            )

        return options_factory
