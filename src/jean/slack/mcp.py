from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server, tool

from jean.approval.gate import ApprovalGate
from jean.approval.policy import deny_reason
from jean.ports import ChatReadError, ChatSurface
from jean.sandbox.files import read_within
from jean.slack.render import render_messages
from jean.slack.timewindow import TimeWindowError, parse_bound

# Long enough for a note, too short for an answer.
PROGRESS_MAX = 400

_UPLOAD_SCHEMA = {
    "type": "object",
    "properties": {
        "filename": {"type": "string"},
        "path": {"type": "string", "description": "local filesystem path to upload"},
        "content": {"type": "string", "description": "inline file content"},
        "title": {"type": "string"},
        "comment": {"type": "string"},
    },
    "required": ["filename"],
}

_CHANNEL_PROP = {
    "type": "string",
    "description": "channel name (#sre-support or sre-support) or id (C0123ABC)",
}

_READ_CHANNEL_SCHEMA = {
    "type": "object",
    "properties": {
        "channel": _CHANNEL_PROP,
        "oldest": {
            "type": "string",
            "description": (
                "start of the window: epoch seconds, 'YYYY-MM-DD' (that whole "
                "local day), or 'YYYY-MM-DDTHH:MM'"
            ),
        },
        "latest": {"type": "string", "description": "end of the window, same forms as oldest"},
        "timezone": {
            "type": "string",
            "description": "IANA timezone dates are read in, e.g. 'Asia/Jakarta'. Default UTC.",
        },
        "limit": {"type": "integer", "description": "max messages, default 50, capped at 200"},
    },
    "required": ["channel"],
}

_READ_THREAD_SCHEMA = {
    "type": "object",
    "properties": {
        "channel": _CHANNEL_PROP,
        "thread_ts": {
            "type": "string",
            "description": "the parent message's ts, as printed by read_channel",
        },
        "timezone": {
            "type": "string",
            "description": (
                "IANA timezone timestamps are shown in, e.g. 'Asia/Jakarta'. Default UTC."
            ),
        },
        "limit": {"type": "integer", "description": "max messages, default 50, capped at 200"},
    },
    "required": ["channel", "thread_ts"],
}


# https://<workspace>.slack.com/archives/<channel>/p<ts without the dot>[?thread_ts=<ts>]
_PERMALINK = re.compile(
    r"/archives/([CGD][A-Z0-9]+)/p(\d{10})(\d{6})(?:\?.*?thread_ts=(\d+\.\d+))?"
)


def parse_permalink(link: str) -> tuple[str, str, str | None] | None:
    """(channel, message ts, parent thread ts or None) from a Slack message link."""
    match = _PERMALINK.search(link)
    if not match:
        return None
    channel, secs, micros, parent = match.groups()
    return channel, f"{secs}.{micros}", parent


def build_slack_mcp(
    chat: ChatSurface,
    gate: ApprovalGate,
    *,
    channel: str,
    thread_ts: str,
    download_dir: str = "slack-files",
    upload_dirs: Sequence[Path] = (),
) -> tuple[Any, list[str], list[SdkMcpTool]]:
    """Build the in-process `jean_slack` MCP server for ONE Slack thread.

    channel/thread_ts are bound here, at construction, rather than read from a
    process-wide slot at call time. One server per session is the whole point:
    the SDK invokes these tools lazily -- long after the turn began -- and a
    single shared server would have every worker's threads reading one mutable
    routing slot, so a slow turn on thread A that replies after thread B has
    started would post into B. Binding per session removes that shared state
    (same reasoning as agent_options.build_can_use_tool). Building a server per
    session is cheap: it is in-process closures, not a child process.

    Each tool's logic lives in a plain module-level-shaped async fn (`_reply`
    etc.) so it is testable by calling `<tool>.handler(args)` directly, without
    going through the SDK wrapper (see tests/test_slack_mcp.py).

    The read tools are the one exception to the per-thread binding above: they
    take an explicit `channel`, because reading somewhere OTHER than this thread
    is the whole point of them. They carry no approval gate -- a read mutates
    nothing, and Slack itself is the authorization (conversations.history fails
    with not_in_channel unless this app was invited), so the decision never
    reaches the model."""

    async def _progress(args: dict[str, Any]) -> dict[str, Any]:
        if len(args["text"]) > PROGRESS_MAX:
            return _error(
                f"not posted: over {PROGRESS_MAX} characters. A progress note is a line or two. "
                "Findings go in the answer that ends your turn."
            )
        ts = await chat.reply(channel, thread_ts, args["text"])
        return {"content": [{"type": "text", "text": f"posted (ts={ts})"}]}

    async def _edit(args: dict[str, Any]) -> dict[str, Any]:
        await chat.edit(channel, args["ts"], args["text"])
        return {"content": [{"type": "text", "text": "edited"}]}

    async def _upload(args: dict[str, Any]) -> dict[str, Any]:
        data: bytes | None = None
        if args.get("path"):
            # jean opens this file, not the sandboxed agent, so without a check `upload`
            # would post jean's own credentials. Relative paths are the agent's cwd.
            path = Path(*upload_dirs[:1], str(args["path"]))
            try:
                data = await asyncio.to_thread(read_within, path, upload_dirs)
            except OSError as exc:
                return _error(f"cannot upload {args['path']}: {exc}")
        await chat.upload(
            channel,
            thread_ts,
            path=data,
            content=args.get("content"),
            filename=args["filename"],
            title=args.get("title"),
            comment=args.get("comment"),
        )
        return {"content": [{"type": "text", "text": f"uploaded {args['filename']}"}]}

    async def _react(args: dict[str, Any]) -> dict[str, Any]:
        await chat.react(channel, args["ts"], args["emoji"])
        return {"content": [{"type": "text", "text": "reacted"}]}

    async def _unreact(args: dict[str, Any]) -> dict[str, Any]:
        await chat.unreact(channel, args["ts"], args["emoji"])
        return {"content": [{"type": "text", "text": "unreacted"}]}

    async def _request_approval(args: dict[str, Any]) -> dict[str, Any]:
        critical = bool(args.get("critical"))
        if not critical:
            # A live thread grant already covers non-critical work here; asking
            # again is exactly the micro-approval loop grants exist to end.
            granted_by = await gate.active_grant(channel, thread_ts)
            if granted_by:
                return {
                    "content": [
                        {
                            "type": "text",
                            "text": f"approved by {granted_by} (thread grant still active)",
                        }
                    ]
                }
        decision = await gate.request(channel, thread_ts, args["summary"], critical=critical)
        verdict = f"approved by {decision.by}" if decision.approved else deny_reason(decision)
        return {"content": [{"type": "text", "text": verdict}]}

    def _error(text: str) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "is_error": True}

    async def _read_channel(args: dict[str, Any]) -> dict[str, Any]:
        timezone = str(args.get("timezone") or "UTC")
        try:
            # The same bare date means midnight as a start and end-of-day as an
            # end, so "today" is one call with one date in both slots.
            oldest = parse_bound(args.get("oldest"), timezone=timezone, end_of_day=False)
            latest = parse_bound(args.get("latest"), timezone=timezone, end_of_day=True)
        except TimeWindowError as exc:
            return _error(str(exc))
        try:
            target = await chat.resolve_channel(str(args["channel"]))
            messages, has_more = await chat.history(
                target,
                oldest=oldest,
                latest=latest,
                limit=int(args.get("limit") or 50),
            )
            rendered = render_messages(messages, timezone=timezone, truncated=has_more)
        except ChatReadError as exc:
            return _error(f"could not read that channel ({exc.code}): {exc}")
        except TimeWindowError as exc:  # a bad timezone with no date bounds
            return _error(str(exc))
        return {"content": [{"type": "text", "text": rendered}]}

    async def _read_thread(args: dict[str, Any]) -> dict[str, Any]:
        timezone = str(args.get("timezone") or "UTC")
        try:
            target = await chat.resolve_channel(str(args["channel"]))
            messages, has_more = await chat.thread_replies(
                target, str(args["thread_ts"]), limit=int(args.get("limit") or 50)
            )
            rendered = render_messages(messages, timezone=timezone, truncated=has_more)
        except ChatReadError as exc:
            return _error(f"could not read that thread ({exc.code}): {exc}")
        except TimeWindowError as exc:  # an unknown timezone reaches rendering
            return _error(str(exc))
        return {"content": [{"type": "text", "text": rendered}]}

    async def _download_file(args: dict[str, Any]) -> dict[str, Any]:
        try:
            path, ref = await chat.download_file(str(args["file_id"]), download_dir)
        except ChatReadError as exc:
            return _error(f"could not download that file ({exc.code}): {exc}")
        text = f"saved {ref.name} ({ref.mimetype or 'unknown type'}, {ref.size} bytes) to {path}"
        return {"content": [{"type": "text", "text": text}]}

    async def _read_link(args: dict[str, Any]) -> dict[str, Any]:
        parsed = parse_permalink(str(args["link"]))
        if parsed is None:
            return _error("not a Slack message link (expected .../archives/<channel>/p<digits>)")
        target, ts, parent = parsed
        try:
            # replies(ts=<parent>) returns the whole thread; for a top-level message
            # it returns that message plus any replies under it.
            messages, has_more = await chat.thread_replies(
                target, parent or ts, limit=int(args.get("limit") or 50)
            )
            rendered = render_messages(
                messages, timezone=str(args.get("timezone") or "UTC"), truncated=has_more
            )
        except ChatReadError as exc:
            return _error(f"could not read that message ({exc.code}): {exc}")
        except TimeWindowError as exc:
            return _error(str(exc))
        return {
            "content": [{"type": "text", "text": f"channel={target} linked ts={ts}\n{rendered}"}]
        }

    async def _lookup_user(args: dict[str, Any]) -> dict[str, Any]:
        try:
            info = await chat.user_info(str(args["user"]))
        except ChatReadError as exc:
            return _error(f"could not look up that user ({exc.code}): {exc}")
        return {
            "content": [{"type": "text", "text": "\n".join(f"{k}: {v}" for k, v in info.items())}]
        }

    tools = [
        tool(
            "progress",
            'Post a short note in the thread while you keep working, such as "on it". Never the '
            "answer or any part of it: that is posted when you end the turn.",
            {"text": str},
        )(_progress),
        tool(
            "edit", "Edit a message previously sent by progress/upload.", {"ts": str, "text": str}
        )(_edit),
        tool("upload", "Upload a file to the current Slack thread.", _UPLOAD_SCHEMA)(_upload),
        tool("react", "Add an emoji reaction to a message.", {"ts": str, "emoji": str})(_react),
        tool("unreact", "Remove an emoji reaction from a message.", {"ts": str, "emoji": str})(
            _unreact
        ),
        tool(
            "request_approval",
            "Ask a human approver before taking a mutating/side-effecting action. "
            "Blocks until a decision is made or the request times out. If an approver "
            "already approved this thread's work, non-critical requests return approved "
            "at once. Set critical: true for security-critical actions (secrets, "
            "production changes, deletes, merges, sharing outside the company, "
            "production IPs): those always ask.",
            {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "critical": {"type": "boolean", "description": "default false"},
                },
                "required": ["summary"],
            },
        )(_request_approval),
        tool(
            "read_channel",
            "Read recent messages from a channel (public or private) this app has been "
            "invited to. Returns each message with its ts, which you pass to "
            "read_thread to open a thread.",
            _READ_CHANNEL_SCHEMA,
        )(_read_channel),
        tool(
            "read_thread",
            "Read the replies under one message, given the channel and the parent message's ts.",
            _READ_THREAD_SCHEMA,
        )(_read_thread),
        tool(
            "read_link",
            "Open a Slack message link (https://<workspace>.slack.com/archives/C.../p...) "
            "and read that message with its thread.",
            {
                "type": "object",
                "properties": {
                    "link": {"type": "string"},
                    "timezone": {"type": "string", "description": "IANA timezone, default UTC"},
                    "limit": {"type": "integer", "description": "max messages, default 50"},
                },
                "required": ["link"],
            },
        )(_read_link),
        tool(
            "download_file",
            "Download a Slack file to local disk so you can open it (Read, unzip, parse). "
            "File ids appear as [file id=F...] in messages you read and as <attachment "
            "id=...> on the message that addressed you. Returns the local path.",
            {
                "type": "object",
                "properties": {"file_id": {"type": "string"}},
                "required": ["file_id"],
            },
        )(_download_file),
        tool(
            "lookup_user",
            "Look up a Slack user by id (U... or <@U...>): name, title, email, timezone.",
            {"type": "object", "properties": {"user": {"type": "string"}}, "required": ["user"]},
        )(_lookup_user),
    ]

    server = create_sdk_mcp_server("jean_slack", tools=tools)
    tool_names = [f"mcp__jean_slack__{t.name}" for t in tools]
    return server, tool_names, tools
