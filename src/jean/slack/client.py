from __future__ import annotations

import contextlib
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from slack_sdk.errors import SlackApiError

from jean.ports import ChatReadError, FileRef, Message
from jean.sandbox.files import OutsideError, write_within
from jean.slack.message_text import message_text
from jean.slack.mrkdwn import chunk_markdown, chunk_text, md_to_mrkdwn

# A Slack conversation id, which is passed through untouched. Slack itself decides
# whether the bot may read it (it must be a member), so the agent gets Slack's own
# honest error rather than a guess made here.
_CHANNEL_ID = re.compile(r"^[CGD][A-Z0-9]+$")
_LIST_PAGE = 1000

# Slack allows more, but a bigger page buys context-window pressure, not value.
READ_LIMIT_MAX = 200
READ_LIMIT_DEFAULT = 50

# Larger files are refused rather than streamed onto the pod's emptyDir.
DOWNLOAD_MAX_BYTES = 100 * 1024 * 1024

Fetch = Callable[[str, str], Awaitable[bytes]]


async def _aiohttp_fetch(url: str, token: str) -> bytes:
    """GET a Slack-hosted file. `url_private*` needs the bot token as a bearer;
    without it Slack answers 200 with its HTML login page, not the file."""
    import aiohttp

    async with (
        aiohttp.ClientSession() as http,
        http.get(url, headers={"Authorization": f"Bearer {token}"}) as resp,
    ):
        resp.raise_for_status()
        if resp.content_type == "text/html" and urlsplit(url).hostname == "files.slack.com":
            raise RuntimeError("Slack returned its login page -- is files:read granted?")
        return await resp.read()


# An edit replaces ONE message, so it cannot spill into a second one.
MARKDOWN_EDIT_MAX = 11000
# Errors that mean "this surface or payload does not take the markdown block".
_BLOCK_ERRORS = {"invalid_blocks", "invalid_blocks_format", "msg_blocks_too_long"}


def _fallback(md: str) -> str:
    """The plain `text` Slack shows in notifications and to clients that do not
    render blocks. Kept short: the block carries the real content."""
    plain = md_to_mrkdwn(md)
    return plain if len(plain) <= 3000 else plain[:2997] + "..."


def _block_rejected(exc: SlackApiError) -> bool:
    response = getattr(exc, "response", None)
    with contextlib.suppress(AttributeError, TypeError):
        return (response.get("error") if response is not None else None) in _BLOCK_ERRORS
    return False


def _file_ref(raw: dict[str, Any]) -> FileRef:
    return FileRef(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or raw.get("title") or raw.get("id") or "file"),
        mimetype=str(raw.get("mimetype") or ""),
        size=int(raw.get("size") or 0),
    )


def _to_message(raw: dict[str, Any]) -> Message:
    # A bot post carries `bot_id` and usually no `user`; falling back keeps the
    # line attributed instead of rendering an anonymous message.
    return Message(
        ts=str(raw.get("ts") or ""),
        user=str(raw.get("user") or raw.get("bot_id") or ""),
        text=message_text(raw),
        thread_ts=raw.get("thread_ts"),
        reply_count=int(raw.get("reply_count") or 0),
        files=tuple(_file_ref(f) for f in raw.get("files") or [] if f.get("id")),
    )


def _read_error(exc: SlackApiError) -> ChatReadError:
    """Slack's error string, carried into a domain error so `slack/mcp.py` can
    report the real reason without importing slack_sdk."""
    response = getattr(exc, "response", None)
    code = "slack_error"
    if response is not None:
        # `response` is a dict on a hand-built error and a SlackResponse from a
        # real call; both carry .get, but neither is guaranteed by the type.
        with contextlib.suppress(AttributeError, TypeError):
            code = response.get("error") or code
    return ChatReadError(code, f"Slack refused the read: {code}")


class SlackSurface:
    """ChatSurface adapter over a Slack `AsyncWebClient` (or any object with
    the same async method surface -- see tests for the fake used here)."""

    def __init__(self, web_client: Any, *, fetch: Fetch = _aiohttp_fetch) -> None:
        self._client = web_client
        self._fetch = fetch
        # name -> id, for this worker's lifetime. Channel ids are stable, so a
        # cold miss costs one paged scan per worker rather than one per read.
        self._channel_ids: dict[str, str] = {}

    async def reply(self, channel: str, thread_ts: str, text: str) -> str:
        """Post markdown as Slack's native `markdown` block, so tables, headings and
        fenced code (with a language tag) render as Slack renders them, instead of
        the lossy mrkdwn conversion. If Slack refuses the block (an older surface,
        a malformed table), that piece goes out the old way rather than not at all."""
        first_ts: str | None = None
        for chunk in chunk_markdown(text):
            ts = await self._post_markdown(channel, thread_ts, chunk)
            if first_ts is None:
                first_ts = ts
        if first_ts is None:  # pragma: no cover -- chunk_markdown always returns >=1 chunk
            raise RuntimeError("reply() posted no chunks; chunk_markdown must yield at least one")
        return first_ts

    async def _post_markdown(self, channel: str, thread_ts: str, md: str) -> str:
        try:
            resp = await self._client.chat_postMessage(
                channel=channel,
                thread_ts=thread_ts,
                text=_fallback(md),
                blocks=[{"type": "markdown", "text": md}],
            )
            return resp["ts"]
        except SlackApiError as exc:
            if not _block_rejected(exc):
                raise
        first_ts: str | None = None
        for piece in chunk_text(md_to_mrkdwn(md)):
            resp = await self._client.chat_postMessage(
                channel=channel, thread_ts=thread_ts, text=piece
            )
            if first_ts is None:
                first_ts = resp["ts"]
        return str(first_ts)

    async def edit(self, channel: str, ts: str, text: str) -> None:
        try:
            await self._client.chat_update(
                channel=channel,
                ts=ts,
                text=_fallback(text),
                blocks=[{"type": "markdown", "text": text[:MARKDOWN_EDIT_MAX]}],
            )
        except SlackApiError as exc:
            if not _block_rejected(exc):
                raise
            await self._client.chat_update(channel=channel, ts=ts, text=md_to_mrkdwn(text))

    async def upload(
        self,
        channel: str,
        thread_ts: str,
        *,
        path: str | bytes | None = None,
        content: str | None = None,
        filename: str,
        title: str | None = None,
        comment: str | None = None,
    ) -> None:
        kwargs: dict[str, Any] = {"channel": channel, "thread_ts": thread_ts, "filename": filename}
        if path is not None:
            kwargs["file"] = path
        if content is not None:
            kwargs["content"] = content
        if title is not None:
            kwargs["title"] = title
        if comment is not None:
            kwargs["initial_comment"] = comment
        await self._client.files_upload_v2(**kwargs)

    async def delete(self, channel: str, ts: str) -> None:
        await self._client.chat_delete(channel=channel, ts=ts)

    async def react(self, channel: str, ts: str, emoji: str) -> None:
        await self._client.reactions_add(channel=channel, name=emoji.strip(":"), timestamp=ts)

    async def unreact(self, channel: str, ts: str, emoji: str) -> None:
        await self._client.reactions_remove(channel=channel, name=emoji.strip(":"), timestamp=ts)

    async def resolve_channel(self, name_or_id: str) -> str:
        """`#sre-support` / `sre-support` / `C0123ABC` -> a channel id."""
        name = name_or_id.strip().lstrip("#")
        if _CHANNEL_ID.match(name):
            return name
        if name in self._channel_ids:
            return self._channel_ids[name]

        cursor: str | None = None
        while True:
            try:
                page = await self._client.conversations_list(
                    types="public_channel,private_channel",
                    exclude_archived=True,
                    limit=_LIST_PAGE,
                    **({"cursor": cursor} if cursor else {}),
                )
            except SlackApiError as exc:
                raise _read_error(exc) from exc
            for channel in page.get("channels") or []:
                if channel.get("name") and channel.get("id"):
                    self._channel_ids[channel["name"]] = channel["id"]
            if name in self._channel_ids:
                return self._channel_ids[name]
            cursor = (page.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                break

        raise ChatReadError(
            "channel_not_found",
            f"no channel named {name_or_id!r} that this app can see -- check the "
            "name; a private channel is visible only once the app is invited to it",
        )

    async def history(
        self,
        channel: str,
        *,
        oldest: float | None = None,
        latest: float | None = None,
        limit: int = READ_LIMIT_DEFAULT,
    ) -> tuple[list[Message], bool]:
        """A window of channel history, OLDEST FIRST, plus whether more exists.

        Slack returns newest-first; the flip happens here so every consumer
        reads a conversation top-to-bottom."""
        kwargs: dict[str, Any] = {
            "channel": channel,
            "limit": max(1, min(limit, READ_LIMIT_MAX)),
        }
        # Slack wants these as strings of epoch seconds.
        if oldest is not None:
            kwargs["oldest"] = f"{oldest:.6f}"
        if latest is not None:
            kwargs["latest"] = f"{latest:.6f}"
        try:
            resp = await self._client.conversations_history(**kwargs)
        except SlackApiError as exc:
            raise _read_error(exc) from exc
        raw = list(resp.get("messages") or [])
        raw.reverse()
        return [_to_message(m) for m in raw], bool(resp.get("has_more"))

    async def thread_replies(
        self, channel: str, thread_ts: str, *, limit: int = READ_LIMIT_DEFAULT
    ) -> tuple[list[Message], bool]:
        """A thread's parent plus its replies. Slack already returns these
        oldest-first with the parent leading -- do NOT reverse."""
        try:
            resp = await self._client.conversations_replies(
                channel=channel,
                ts=thread_ts,
                limit=max(1, min(limit, READ_LIMIT_MAX)),
            )
        except SlackApiError as exc:
            raise _read_error(exc) from exc
        return [_to_message(m) for m in (resp.get("messages") or [])], bool(resp.get("has_more"))

    async def download_file(self, file_id: str, dest_dir: str) -> tuple[str, FileRef]:
        try:
            info = await self._client.files_info(file=file_id)
        except SlackApiError as exc:
            raise _read_error(exc) from exc
        raw = info.get("file") or {}
        ref = _file_ref(raw)
        if ref.size > DOWNLOAD_MAX_BYTES:
            raise ChatReadError(
                "file_too_large", f"{ref.name} is {ref.size} bytes; the cap is {DOWNLOAD_MAX_BYTES}"
            )
        url = raw.get("url_private_download") or raw.get("url_private")
        if not url:
            raise ChatReadError(
                "no_download_url", f"{ref.name} has no downloadable content (external or deleted?)"
            )
        data = await self._fetch(url, str(getattr(self._client, "token", "") or ""))
        # Only the basename: a file name is user-chosen and must not walk out of dest_dir.
        safe = Path(ref.name).name.replace("\x00", "")
        if safe in ("", ".", ".."):
            safe = ref.id
        target = Path(dest_dir) / ref.id / safe
        try:
            # The agent owns what is under the parent, so it could have left a symlink.
            write_within(target, data, [Path(dest_dir).parent])
        except OutsideError as exc:
            raise ChatReadError("unsafe_path", str(exc)) from exc
        return str(target), ref

    async def is_bot_user(self, user_id: str) -> bool:
        """Is this Slack user a bot (or Slackbot)? Raises on a failed lookup."""
        if user_id == "USLACKBOT":
            return True
        resp = await self._client.users_info(user=user_id)
        return bool((resp.get("user") or {}).get("is_bot"))

    async def user_info(self, user_id: str) -> dict[str, str]:
        try:
            resp = await self._client.users_info(user=user_id.strip().strip("<@>"))
        except SlackApiError as exc:
            raise _read_error(exc) from exc
        user = resp.get("user") or {}
        profile = user.get("profile") or {}
        fields = {
            "id": user.get("id"),
            "name": user.get("name"),
            "real_name": profile.get("real_name") or user.get("real_name"),
            "display_name": profile.get("display_name"),
            "title": profile.get("title"),
            "email": profile.get("email"),
            "timezone": user.get("tz"),
            "is_bot": "true" if user.get("is_bot") else None,
            "deleted": "true" if user.get("deleted") else None,
        }
        return {k: str(v) for k, v in fields.items() if v}

    async def set_status(self, channel: str, thread_ts: str, status: str) -> None:
        # Best-effort Slack nicety: the `assistant:write` scope may be absent,
        # or the surface may not support thread status at all -- swallow it.
        with contextlib.suppress(Exception):
            await self._client.assistant_threads_setStatus(
                channel_id=channel, thread_ts=thread_ts, status=status
            )
