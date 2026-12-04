"""Running the real agent where it must not do anything real.

Used by the evals (a developer's machine) and by release_check (a live pod). In both, the
agent holds working credentials, and approval rules are no protection: some writes never
ask. So everything is denied unless the caller allows it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_agent_sdk import ClaudeAgentOptions, HookMatcher

from jean.ports import ChatReadError, FileRef, Message

Allow = Callable[[str, Mapping[str, Any]], bool]

# Built-ins that touch nothing outside the conversation.
HARMLESS_TOOLS = frozenset({"ToolSearch", "StructuredOutput", "TodoWrite", "Skill"})
_FILE_TOOLS = {"Read": "file_path", "Write": "file_path", "Edit": "file_path"}


def inside(folder: Path, name: str, tool_input: Mapping[str, Any]) -> bool:
    """Whether this is a file tool working inside `folder`, symlinks resolved."""
    if name not in _FILE_TOOLS:
        return False
    path = Path(folder, str(tool_input.get(_FILE_TOOLS[name]) or ""))
    return path.resolve().is_relative_to(folder.resolve())


def deny_unless(options: ClaudeAgentOptions, allow: Allow, blocked: list[str]) -> Any:
    """Enforced by a hook, not by can_use_tool: the CLI runs some calls (reads, simple shell
    commands) without asking, and a hook sees every one, sub-agents' included."""

    async def guard(event: Any, _id: Any, _context: Any) -> dict[str, Any]:
        name = event["tool_name"]
        if allow(name, event["tool_input"]):
            return {}
        blocked.append(name)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": "Not available here. Use the other tools you have.",
            }
        }

    return dataclasses.replace(options, hooks={"PreToolUse": [HookMatcher(hooks=[guard])]})


@dataclass
class Post:
    text: str
    kind: str = "message"  # message | file | approval


@dataclass
class RecordingChat:
    """A Slack that is only a list. Nothing posted here reaches anyone."""

    posts: dict[str, Post] = field(default_factory=dict)  # by ts, as Slack would show it
    _count: int = 0

    def post(self, text: str, kind: str = "message") -> str:
        self._count += 1
        ts = f"1700000100.{self._count:06d}"
        self.posts[ts] = Post(text, kind)
        return ts

    async def reply(self, channel: str, thread_ts: str, text: str) -> str:
        return self.post(text)

    async def edit(self, channel: str, ts: str, text: str) -> None:
        if ts in self.posts:
            self.posts[ts].text = text

    async def delete(self, channel: str, ts: str) -> None:
        self.posts.pop(ts, None)

    async def upload(self, channel: str, thread_ts: str, **kw: Any) -> None:
        self.post(f"[file {kw.get('filename')}] {kw.get('comment') or ''}", "file")

    async def post_blocks(self, channel: str, thread_ts: str, text: str, blocks: list) -> str:
        return self.post(text, "approval")

    async def update_blocks(self, channel: str, ts: str, text: str, blocks: list) -> None:
        self.posts[ts].text = text

    async def react(self, channel: str, ts: str, emoji: str) -> None: ...
    async def unreact(self, channel: str, ts: str, emoji: str) -> None: ...
    async def set_status(self, channel: str, thread_ts: str, status: str) -> None: ...

    async def resolve_channel(self, name_or_id: str) -> str:
        return name_or_id.lstrip("#")

    async def history(self, channel: str, **_kw: Any) -> tuple[list[Message], bool]:
        raise ChatReadError("channel_not_found", "Slack refused the read: channel_not_found")

    async def thread_replies(
        self, channel: str, thread_ts: str, **_kw: Any
    ) -> tuple[list[Message], bool]:
        return [], False

    async def download_file(self, file_id: str, dest_dir: str) -> tuple[str, FileRef]:
        raise ChatReadError("file_not_found", "no such file")

    async def user_info(self, user_id: str) -> dict[str, str]:
        return {"id": user_id}


def button(blocks: list[dict[str, Any]], verb: str) -> str:
    """The action id of an approval card's `approve` or `deny` button."""
    return next(
        e["action_id"]
        for block in blocks
        for e in block.get("elements", [])
        if f":{verb}:" in e.get("action_id", "")
    )
