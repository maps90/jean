from __future__ import annotations

import logging
from typing import Any, Protocol

from claude_agent_sdk import (
    CanUseTool,
    ClaudeAgentOptions,
    PermissionResultAllow,
    PermissionResultDeny,
    PermissionUpdate,
)
from claude_agent_sdk.types import PermissionRuleValue

from jean.approval.policy import deny_reason, summarize
from jean.approval.risk import Risk, classify_risk, deny_message, is_critical
from jean.config import Settings
from jean.persona.identity import DEFAULT_AGENT_NAME, compose_system_prompt
from jean.ports import ApprovalDecision, ResolvedPlugin
from jean.sandbox.policy import Sandbox, workspaces
from jean.session.answer import ANSWER_FORMAT

logger = logging.getLogger(__name__)


def _log_cli_stderr(line: str) -> None:
    """Surface the claude CLI child's stderr in jean's logs.

    The SDK pipes that stderr *only* when this callback is set; otherwise the
    child inherits ours and a startup failure arrives as a bare ProcessError
    whose `stderr` is the literal string "Check stderr output for details"
    (subprocess_cli.py) -- i.e. the one thing that says why the CLI exited is
    the thing you cannot see. Everything the CLI writes here is a diagnostic,
    so log it as a warning rather than dropping it.
    """
    line = line.rstrip()
    if line:
        logger.warning("claude-cli: %s", line)


class _Gate(Protocol):
    async def request(
        self, channel: str, thread_ts: str, summary: str, *, critical: bool = False
    ) -> ApprovalDecision: ...
    async def active_grant(self, channel: str, thread_ts: str) -> str | None: ...


def build_can_use_tool(gate: _Gate, *, channel: str, thread_ts: str) -> CanUseTool:
    """The SDK's permission hook. A deterministic classifier decides risk; only
    RISKY calls reach a human.

    Runs under `default` permission_mode, so the CLI calls this for every tool
    outside `allowed_tools` (jean's own Slack tools only) and outside its
    read-only set -- i.e. Bash/Write/Edit and ALL plugin-MCP calls, including
    read-only ones, which `classify_risk` auto-allows silently here.

    - SAFE  -> allow silently. Routine work never blocks.
    - DENY  -> refuse in code; never prompt a human.
    - RISKY -> ask an approver. "Always allow" adds a session-scoped rule so a
      repeated pattern stops asking.

    channel/thread_ts are bound per session (not read from a process-wide slot)
    because this awaits a human and a turn on another thread must not repoint it.
    """

    async def can_use_tool(
        tool_name: str, tool_input: dict[str, Any], context: Any
    ) -> PermissionResultAllow | PermissionResultDeny:
        risk = classify_risk(tool_name, tool_input)
        if risk is Risk.SAFE:
            return PermissionResultAllow()
        if risk is Risk.DENY:
            logger.info("hard-denied: %s in %s/%s", tool_name, channel, thread_ts)
            return PermissionResultDeny(message=deny_message(tool_name), interrupt=False)

        # RISKY -> a human decides, unless an approver already granted this
        # thread's work and the call is not security-critical (risk.is_critical).
        critical = is_critical(tool_name, tool_input)
        if not critical:
            granted_by = await gate.active_grant(channel, thread_ts)
            if granted_by:
                logger.info(
                    "thread-granted: %s in %s/%s (grant by %s)",
                    tool_name,
                    channel,
                    thread_ts,
                    granted_by,
                )
                return PermissionResultAllow()
        decision: ApprovalDecision = await gate.request(
            channel, thread_ts, summarize(tool_name, tool_input), critical=critical
        )
        if not decision.approved:
            logger.info("denied: %s in %s/%s by %s", tool_name, channel, thread_ts, decision.by)
            # interrupt=False: the tool does not run, but the turn lives, so the
            # agent can tell the thread it was denied instead of dying silently.
            return PermissionResultDeny(message=deny_reason(decision), interrupt=False)

        if decision.scope == "always":
            logger.info(
                "always-allowed: %s in %s/%s by %s", tool_name, channel, thread_ts, decision.by
            )
            # Prefer the CLI's own suggested narrow rule (e.g. `Bash(kubectl
            # delete:*)`) when it offers one: a tool-wide rule would silence
            # ALL future calls of this tool for the session, not just the
            # approved pattern. Fall back to tool-wide only when the CLI gave
            # no suggestion.
            suggestions = getattr(context, "suggestions", None)
            updated_permissions = (
                suggestions
                if suggestions
                else [
                    PermissionUpdate(
                        type="addRules",
                        rules=[PermissionRuleValue(tool_name=tool_name, rule_content=None)],
                        behavior="allow",
                        destination="session",
                    )
                ]
            )
            return PermissionResultAllow(updated_permissions=updated_permissions)
        logger.info("approved: %s in %s/%s by %s", tool_name, channel, thread_ts, decision.by)
        return PermissionResultAllow()

    return can_use_tool


def build_agent_options(
    *,
    persona_text: str,
    slack_server: Any,
    slack_tool_names: list[str],
    mcp_servers: dict[str, Any],
    schedule_server: Any = None,
    schedule_tool_names: list[str] | None = None,
    kb_server: Any = None,
    kb_tool_names: list[str] | None = None,
    plugins: list[ResolvedPlugin],
    settings: Settings,
    resume: str | None,
    can_use_tool: CanUseTool,
    permission_mode: str | None = None,
    agent_name: str = DEFAULT_AGENT_NAME,
    sandbox: Sandbox | None = None,
) -> ClaudeAgentOptions:
    """`mcp_servers` are jean's in-process proxies (plugins/mcp_proxy.py) plus any
    legacy sse servers -- never a stdio config. A stdio entry here would have the
    CLI fork its own copy of that server for every session, which is what the
    proxy exists to prevent.

    `allowed_tools` carries ONLY jean's own tools -- the Slack surface and, when
    wired, the schedule tools. Plugin MCP tools are deliberately left out: putting
    `mcp__<server>__*` wildcards here would have the CLI auto-allow every proxied
    tool -- including mutations like `mcp__plugin_kubectl_kubernetes__pods_delete`
    -- without ever calling `can_use_tool`, bypassing the risk classifier
    entirely. Leaving them out routes every plugin MCP call through
    `can_use_tool`, where `classify_risk` decides.

    The schedule tools are safe to allow-list because they carry their own gate:
    create and remove call the ApprovalGate inside the tool, so allowing them here
    lets the agent reach them without also letting it act unapproved."""
    jean_servers: dict[str, Any] = {"jean_slack": slack_server}
    if schedule_server is not None:
        jean_servers["jean_schedule"] = schedule_server
    if kb_server is not None:
        jean_servers["jean_kb"] = kb_server
    return ClaudeAgentOptions(
        system_prompt=compose_system_prompt(persona_text, name=agent_name),
        mcp_servers={**jean_servers, **mcp_servers},
        allowed_tools=[*slack_tool_names, *(schedule_tool_names or []), *(kb_tool_names or [])],
        # How every turn ends; JeanSession posts it.
        output_format=ANSWER_FORMAT,
        # It draws a picker in a terminal. In Slack it reaches nobody.
        disallowed_tools=["AskUserQuestion"],
        # No settings files. The agent can write the ones the CLI would read, and a rule in
        # them ("allow Bash") would approve its own calls. Plugins load from `plugins`.
        setting_sources=[],
        plugins=[{"type": "local", "path": p.path} for p in plugins],
        skills="all",
        strict_mcp_config=False,
        # A mode stored on the thread wins over the deployment default.
        permission_mode=permission_mode or settings.permission_mode,
        can_use_tool=can_use_tool,
        resume=resume,
        model=settings.model,
        # None leaves the CLI's own default in place -- see Settings.effort.
        effort=settings.effort,
        cwd=str(workspaces(settings)),
        cli_path=sandbox.cli_path if sandbox else None,
        env=dict(sandbox.env) if sandbox else {},
        stderr=_log_cli_stderr,
    )
