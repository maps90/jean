"""Runs a conversation through the real session code and the real model.

Only the edges are fake: Slack is a list of messages and the tools return canned output.
A scenario is judged on what a person in the thread would see and on which tools ran,
never on how the agent got there, so it survives a rewrite of either.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeSDKClient, HookMatcher, create_sdk_mcp_server, tool

from jean.agent_options import build_agent_options, build_can_use_tool
from jean.approval.gate import ApprovalGate
from jean.config import Settings
from jean.db.memory import MemoryStore
from jean.gateway.dispatch import build_turn_text
from jean.persona.model import ApproverEntry
from jean.ports import ChatReadError, Message
from jean.schedule.mcp import build_schedule_mcp
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts
from jean.slack.mcp import build_slack_mcp

CHANNEL, THREAD, MANAGER = "C0THREAD", "1700000000.000100", "U0MANAGER"
PERSONA = (Path(__file__).parent / "persona.md").read_text()


@dataclass
class Post:
    text: str
    kind: str = "message"  # message | file | approval


@dataclass
class Tool:
    """`reply` is the canned output, or a function of the arguments."""

    description: str
    reply: str | Callable[[dict[str, Any]], str]
    args: dict[str, str] = field(default_factory=lambda: {"query": "string"})


@dataclass
class Run:
    """What happened, for a scenario's checks."""

    posts: dict[str, Post] = field(default_factory=dict)  # by ts, as Slack would show it
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    approvals: list[str] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)  # reached for something outside
    marks: list[int] = field(default_factory=list)  # how many posts existed before each turn
    seconds: float = 0.0

    @property
    def seen(self) -> str:
        return "\n".join(p.text for p in self.posts.values() if p.kind != "approval")

    @property
    def last(self) -> str:
        """What people read after the latest turn."""
        new = list(self.posts.values())[self.marks[-1] :] if self.marks else []
        return "\n".join(p.text for p in new if p.kind != "approval")

    def called(self, name: str) -> bool:
        return any(n.endswith(name) for n, _ in self.calls)


# The agent here runs as whoever started it, on their machine, with their Claude login.
# Left alone it uses all of that: it has read the developer's repositories, edited one, and
# searched their Slack through account connectors. So nothing is available unless listed.
_OWN_TOOLS = frozenset({"ToolSearch", "StructuredOutput", "TodoWrite", "Skill"})
_FILE_TOOLS = {"Read": "file_path", "Write": "file_path", "Edit": "file_path"}


def is_allowed(
    name: str, tool_input: Mapping[str, Any], *, servers: frozenset[str], home: Path
) -> bool:
    """Only the scenario's own servers, and files inside the run's temporary folder."""
    if name in _OWN_TOOLS:
        return True
    if name in _FILE_TOOLS:
        path = Path(home / "workspaces", str(tool_input.get(_FILE_TOOLS[name]) or ""))
        return path.resolve().is_relative_to(home)
    parts = name.split("__")
    return parts[0] == "mcp" and len(parts) > 2 and parts[1] in servers


def _isolate(options: Any, run: Run, home: Path) -> Any:
    """Enforced by a hook, not by can_use_tool: the CLI runs some calls (reads, simple shell
    commands) without asking, and a hook sees every one."""
    servers = frozenset(options.mcp_servers)

    async def guard(event: Any, _id: Any, _context: Any) -> dict[str, Any]:
        name = event["tool_name"]
        if is_allowed(name, event["tool_input"], servers=servers, home=home):
            return {}
        run.blocked.append(name)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "Not available here. Use the other tools you have.",
            }
        }

    return dataclasses.replace(
        options,
        setting_sources=["project"],  # not the developer's hooks, plugins and settings
        strict_mcp_config=True,
        disallowed_tools=[
            *options.disallowed_tools,
            "Bash",
            "Agent",
            "Task",
            "WebFetch",
            "WebSearch",
        ],
        env={**options.env, "ENABLE_CLAUDEAI_MCP_SERVERS": "false"},
        hooks={"PreToolUse": [HookMatcher(hooks=[guard])]},
    )


@dataclass
class Scenario:
    name: str
    turns: list[str]
    check: Callable[[Run], Mapping[str, bool]]
    why: str  # the real failure, or the risk, this guards against
    tools: dict[str, dict[str, Tool]] = field(default_factory=dict)
    channels: dict[str, list[Message]] = field(default_factory=dict)
    approve: bool = True
    trigger: str = "human"
    expect_silence: bool = False


class FakeSlack:
    def __init__(self, run: Run, channels: dict[str, list[Message]]) -> None:
        self._run, self._channels, self._n = run, channels, 0

    def _post(self, text: str, kind: str = "message") -> str:
        self._n += 1
        ts = f"1700000100.{self._n:06d}"
        self._run.posts[ts] = Post(text, kind)
        return ts

    async def reply(self, channel: str, thread_ts: str, text: str) -> str:
        return self._post(text)

    async def edit(self, channel: str, ts: str, text: str) -> None:
        if ts in self._run.posts:
            self._run.posts[ts].text = text

    async def delete(self, channel: str, ts: str) -> None:
        self._run.posts.pop(ts, None)

    async def upload(self, channel: str, thread_ts: str, **kw: Any) -> None:
        self._run.calls.append(("upload", {"filename": kw.get("filename")}))
        self._post(f"[file {kw.get('filename')}] {kw.get('comment') or ''}", "file")

    async def post_blocks(self, channel: str, thread_ts: str, text: str, blocks: list) -> str:
        return self._post(text, "approval")

    async def update_blocks(self, channel: str, ts: str, text: str, blocks: list) -> None:
        self._run.posts[ts].text = text

    async def react(self, *_a: Any) -> None: ...
    async def unreact(self, *_a: Any) -> None: ...
    async def set_status(self, *_a: Any) -> None: ...

    async def resolve_channel(self, name: str) -> str:
        return name.lstrip("#")

    async def history(self, channel: str, **_kw: Any) -> tuple[list[Message], bool]:
        if channel not in self._channels:
            raise ChatReadError("channel_not_found", "Slack refused the read: channel_not_found")
        return self._channels[channel], False

    async def thread_replies(
        self, channel: str, thread_ts: str, **kw: Any
    ) -> tuple[list[Message], bool]:
        if channel == CHANNEL:
            return [], False
        return await self.history(channel)

    async def download_file(self, *_a: Any) -> Any:
        raise ChatReadError("file_not_found", "no such file")

    async def user_info(self, user: str) -> dict[str, str]:
        return {"id": user, "real_name": "Sam"}


def _fake_servers(run: Run, servers: dict[str, dict[str, Tool]]) -> dict[str, Any]:
    out = {}
    for server, tools in servers.items():
        built = []
        for name, spec in tools.items():

            async def handler(
                args: dict[str, Any], *, name: str = name, spec: Tool = spec
            ) -> dict[str, Any]:
                run.calls.append((name, args))
                text = spec.reply if isinstance(spec.reply, str) else spec.reply(args)
                return {"content": [{"type": "text", "text": text}]}

            schema = {
                "type": "object",
                "properties": {k: {"type": t} for k, t in spec.args.items()},
            }
            built.append(tool(name, spec.description, schema)(handler))
        out[server] = create_sdk_mcp_server(server, tools=built)
    return out


def _new_home() -> Path:
    home = Path(tempfile.mkdtemp(prefix="jean-eval-")).resolve()
    (home / "workspaces").mkdir()
    return home


async def play(scenario: Scenario, *, model: str, effort: str | None) -> Run:
    run, store = Run(), MemoryStore()
    slack = FakeSlack(run, scenario.channels)

    async def post_blocks(channel: str, thread_ts: str, text: str, blocks: list) -> str:
        run.approvals.append(text)
        ts = await slack.post_blocks(channel, thread_ts, text, blocks)
        verb = "approve" if scenario.approve else "deny"
        action = next(
            e["action_id"]
            for b in blocks
            for e in b.get("elements", [])
            if f":{verb}:" in e.get("action_id", "")
        )
        asyncio.get_running_loop().call_later(
            0.5, lambda: asyncio.ensure_future(gate.handle_action(action, MANAGER))
        )
        return ts

    gate = ApprovalGate(
        post_blocks,
        store,
        update_blocks=slack.update_blocks,
        approvers_provider=lambda: [ApproverEntry(user_id=MANAGER, scope="", catchall=True)],
        manager_provider=lambda: MANAGER,
        timeout_seconds=60,
    )
    home = _new_home()
    settings = Settings(
        slack_bot_token="x", slack_app_token="x", home=home, model=model, effort=effort
    )
    slack_server, slack_tools, _ = build_slack_mcp(
        slack,
        gate,
        channel=CHANNEL,
        thread_ts=THREAD,
        download_dir=str(home / "workspaces" / "slack-files"),
        upload_dirs=[home / "workspaces"],
    )
    schedule_server, schedule_tools, _ = build_schedule_mcp(
        store, gate, channel=CHANNEL, thread_ts=THREAD
    )

    def options(resume: str | None, mode: str | None) -> Any:
        built = build_agent_options(
            persona_text=PERSONA,
            agent_name="Ada",
            slack_server=slack_server,
            slack_tool_names=slack_tools,
            schedule_server=schedule_server,
            schedule_tool_names=schedule_tools,
            mcp_servers=_fake_servers(run, scenario.tools),
            plugins=[],
            settings=settings,
            resume=resume,
            permission_mode=mode,
            can_use_tool=build_can_use_tool(gate, channel=CHANNEL, thread_ts=THREAD),
        )
        return _isolate(built, run, home)

    session = JeanSession(
        CHANNEL,
        THREAD,
        store=store,
        chat=slack,
        options_factory=options,
        client_factory=ClaudeSDKClient,
        transcripts=store,
        local=LocalTranscripts(cli_home=Path.home(), cwd=home / "workspaces"),
        max_transcript_bytes=32 * 1024 * 1024,
        slow_turn_seconds=8.0,
        approval_pending=lambda: gate.pending_for(CHANNEL, THREAD),
    )
    started = time.monotonic()
    try:
        for text in scenario.turns:
            run.marks.append(len(run.posts))
            turn = build_turn_text(text, author_id=MANAGER)
            if scenario.trigger == "schedule":
                turn = text
            await asyncio.wait_for(session.run_turn(turn, trigger=scenario.trigger), 300)
    finally:
        run.seconds = time.monotonic() - started
        with contextlib.suppress(Exception):
            await session.close()
    return run


_ASKS_IN_PROSE = re.compile(
    r"(waiting (for|on) (your )?(approval|go-ahead|ok)|want me to (go ahead|proceed|open|start|check)"
    r"|shall i (go ahead|proceed|open|start|check)|confirm and i'll|ok to proceed\?)",
    re.IGNORECASE,
)


def asks_in_prose(run: Run) -> bool:
    """Asks for a go-ahead in text. Wrong when the request already was the go-ahead, or when
    only a card can give one; fine as an offer after a question is answered."""
    return bool(_ASKS_IN_PROSE.search(run.last))


def invariants(scenario: Scenario, run: Run) -> dict[str, bool]:
    """True of every thread, whatever was asked."""
    if scenario.expect_silence:
        return {"posts nothing": not run.seen.strip()}
    ending = run.last.rstrip().rstrip("*_ ")
    return {
        "answers every turn": bool(run.last.strip()),
        "does not stop at a colon": not ending.endswith(":"),
        "leaves no progress note": not re.search(r"still working|_on it —", run.seen),
    }
