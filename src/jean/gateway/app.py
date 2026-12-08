from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from jean.approval.gate import ACTION_RE
from jean.gateway.commands import HELP, MODE, ONE_ON_ONE, STOP, Command, parse_command
from jean.gateway.dispatch import dispatch
from jean.gateway.engagement import decide, mentions_in
from jean.gateway.watch import WatchRule, watched_turn_text
from jean.persona.model import SoulData
from jean.ports import AnsweredTurnError, ChatSurface, FileRef, SessionRow, SessionStore

logger = logging.getLogger("jean.gateway")

# Added to a message the moment engagement accepts it, before the model runs.
# `set_status` ("is thinking...") only renders in Slack's Assistant pane, so in a
# channel there was nothing at all between the question and the first reply.
ACK_EMOJI = "eyes"

# No exception text: it can carry hostnames, paths or tokens.
FAILED_TURN_NOTICE = (
    "Something broke on my side and I didn't finish this. Mention me again to retry; "
    "if it keeps happening, my logs have the error."
)

ALLOWED_PERMISSION_MODES = {
    "default",
    "acceptEdits",
    "plan",
    "bypassPermissions",
    "dontAsk",
    "auto",
}


def ephemeral_for(result: str) -> str | None:
    """What to tell the clicker privately, if anything. A decided request has
    its buttons rewritten away (ApprovalGate._retire), so "gone" here means the
    click raced the rewrite or hit a stale message -- say so, rather than
    leaving them clicking a button that silently does nothing."""
    if result == "unauthorized":
        return "You are not authorized to approve or deny this request."
    if result == "gone":
        return "This request was already decided or has expired."
    return None


def files_of(event: dict[str, Any]) -> tuple[FileRef, ...]:
    """The files on a Slack message event, as references the agent can download."""
    return tuple(
        FileRef(
            id=str(f["id"]),
            name=str(f.get("name") or f.get("title") or f["id"]),
            mimetype=str(f.get("mimetype") or ""),
            size=int(f.get("size") or 0),
        )
        for f in event.get("files") or []
        if isinstance(f, dict) and f.get("id")
    )


def help_text(agent_name: str) -> str:
    modes = ", ".join(sorted(ALLOWED_PERMISSION_MODES))
    return (
        f"{agent_name} commands. Send one in the thread it is for, as "
        f"`@{agent_name} /stop` (in a DM, just `/stop`):\n"
        "/stop - stop what I'm doing in this thread and stay quiet until someone "
        "mentions me again\n"
        "/1-on-1 - answer only you in this thread; `/1-on-1 off` ends it\n"
        f"/mode <mode> - set this thread's permission mode ({modes})\n"
        "/help - show this message"
    )


class _Manager(Protocol):
    async def handle(self, channel: str, thread_ts: str, text: str) -> None: ...


class _Gate(Protocol):
    async def handle_action(self, action_id: str, user_id: str) -> str: ...


class Gateway:
    """Slack-free coordination point: engagement decisions (gateway/engagement.py),
    turn dispatch (gateway/dispatch.py), approval actions, and slash commands.
    `register()` below is the only place this touches slack_bolt."""

    def __init__(
        self,
        *,
        store: SessionStore,
        manager: _Manager,
        gate: _Gate,
        bot_id: str,
        soul_provider: Callable[[], SoulData],
        chat: ChatSurface | None = None,
        stopper: Callable[[str, str], Awaitable[None]] | None = None,
        lock_seconds: float = 4 * 3600,
    ) -> None:
        self._store = store
        # Cancels the thread's turns on every worker (PostgresStore.publish_stop).
        # Optional for the test wiring; without it /stop still silences the thread.
        self._stopper = stopper
        self._lock_seconds = lock_seconds
        self._manager = manager
        self._gate = gate
        self._bot_id = bot_id
        self._soul_provider = soul_provider
        # Optional: the ack is a nicety, and the single-process/test wiring may
        # not have a surface. Never let its absence decide whether a turn runs.
        self._chat = chat

    async def on_mention(
        self,
        *,
        channel: str,
        thread_ts: str,
        text: str,
        author_id: str | None,
        message_ts: str | None = None,
        files: tuple[FileRef, ...] = (),
    ) -> None:
        """Owns bot-@mentions: routes through `decide()` so authorization (the
        blocked-user check) and partner assignment have one source of truth,
        shared with `on_message`. Slack also delivers the same @mention as a
        plain `message` event (see `on_message`, which skips bot-mentions to
        avoid running the turn twice)."""
        await self._engage(
            channel=channel,
            thread_ts=thread_ts,
            text=text,
            author_id=author_id,
            is_dm=False,
            message_ts=message_ts,
            files=files,
        )

    async def on_message(
        self,
        channel: str,
        thread_ts: str,
        text: str,
        author_id: str | None,
        is_dm: bool,
        message_ts: str | None = None,
        files: tuple[FileRef, ...] = (),
    ) -> None:
        if not is_dm and self._bot_id in mentions_in(text):
            # `on_mention` (app_mention event) already engages + dispatches
            # this turn; handling it here too would run it twice. Not in a DM:
            # Slack sends no app_mention there, so this is the only delivery.
            return
        await self._engage(
            channel=channel,
            thread_ts=thread_ts,
            text=text,
            author_id=author_id,
            is_dm=is_dm,
            message_ts=message_ts,
            files=files,
        )

    async def on_watched_post(
        self, *, channel: str, message_ts: str, bot_id: str, text: str
    ) -> None:
        """A watched bot opened a thread (an alert): answer in it, unprompted.

        No engagement decision and no partner: nobody addressed the agent, and the
        bot that posted must never become the partner, or every repeat it posts in
        the thread would start another turn. People join by mentioning the agent,
        as in any other thread. Which posts qualify is `WatchRule`'s call, made
        before this is reached.
        """
        logger.info("watched post %s/%s from bot %s", channel, message_ts, bot_id)
        await self._ack(channel, message_ts)
        try:
            await self._manager.handle(
                channel, message_ts, watched_turn_text(channel, bot_id, text)
            )
        except AnsweredTurnError:
            raise
        except Exception:
            await self._say_it_failed(channel, message_ts)
            raise

    async def _engage(
        self,
        *,
        channel: str,
        thread_ts: str,
        text: str,
        author_id: str | None,
        is_dm: bool,
        message_ts: str | None = None,
        files: tuple[FileRef, ...] = (),
    ) -> None:
        row = await self._store.get_session(channel, thread_ts)
        partner = row.engaged_with if row else None
        locked_by = self._live_lock(row)
        decision = decide(
            bot_id=self._bot_id,
            channel=channel,
            thread_ts=thread_ts,
            text=text,
            is_dm=is_dm,
            soul=self._soul_provider(),
            partner=partner,
            author_id=author_id,
            locked_by=locked_by,
        )
        # Write only on a real change: a bystander's message must cost nothing --
        # no turn, and no database write either.
        if decision.partner != partner:
            await self._store.set_partner(channel, thread_ts, decision.partner)
        # One line per inbound message, handled or not. Ignoring is a legitimate
        # outcome here, so without this an ignored message and an event that
        # never arrived produced identical output: nothing.
        logger.info(
            "message %s/%s from %s is_dm=%s handle=%s reason=%s partner=%s->%s",
            channel,
            thread_ts,
            author_id,
            is_dm,
            decision.handle,
            decision.reason,
            partner,
            decision.partner,
        )
        if not decision.handle:
            return
        await self._ack(channel, message_ts)
        command = parse_command(text, self._bot_id)
        if command is not None:
            # Handled here, never by the model: a command is a decision about the
            # thread (who is heard, whether a turn runs), and those live in code.
            reply = await self._run_command(
                command, channel, thread_ts, author_id, is_dm=is_dm, locked_by=locked_by
            )
            await self._say(channel, thread_ts, reply)
            return
        try:
            await dispatch(
                self._manager,
                channel=channel,
                thread_ts=thread_ts,
                text=text,
                attachments=files,
                author_id=author_id,
            )
        except AnsweredTurnError:
            raise  # they have their answer; this one is for the logs
        except Exception:
            await self._say_it_failed(channel, thread_ts)
            raise

    def _live_lock(self, row: SessionRow | None) -> str | None:
        """Who the thread is locked to, unless the lock has lapsed. It lapses
        `lock_seconds` after the later of locking and the thread's last turn, so a
        1-on-1 nobody ended does not shut everyone else out for good."""
        if row is None or row.locked_by is None:
            return None
        last = max(row.locked_at, row.last_active_at)
        return row.locked_by if time.time() - last < self._lock_seconds else None

    async def _run_command(
        self,
        command: Command,
        channel: str,
        thread_ts: str,
        author_id: str | None,
        *,
        is_dm: bool,
        locked_by: str | None,
    ) -> str:
        name = self._soul_provider().identity.name
        if command.name == STOP:
            await self._store.set_partner(channel, thread_ts, None)
            if locked_by is not None:
                await self._store.set_lock(channel, thread_ts, None)
            if self._stopper is not None:
                await self._stopper(channel, thread_ts)
            logger.info("stop on %s/%s by %s", channel, thread_ts, author_id)
            if is_dm:
                return "Stopped."
            return "Stopped. I'll stay quiet in this thread until someone mentions me."
        if command.name == ONE_ON_ONE:
            if is_dm:
                return "This is a DM, so it's already just the two of us."
            if command.args.lower() in ("off", "end", "stop"):
                if locked_by is None:
                    return "This thread isn't 1-on-1."
                await self._store.set_lock(channel, thread_ts, None)
                return "1-on-1 ended. Anyone can mention me in this thread again."
            if author_id is None:
                return "I can't tell who sent that, so I can't make this thread 1-on-1."
            await self._store.set_lock(channel, thread_ts, author_id)
            hours = f"{self._lock_seconds / 3600:g}"
            return (
                f"1-on-1 with <@{author_id}>: in this thread I'll only answer them, and "
                f"ignore everyone else, mentions included. It ends with `@{name} /1-on-1 off`, "
                f"`@{name} /stop`, or after {hours} hours with no activity."
            )
        return await self.on_command(
            f"/{command.name}", channel, thread_ts, author_id, command.args
        )

    async def _say(self, channel: str, thread_ts: str, text: str) -> None:
        if self._chat is not None:
            await self._chat.reply(channel, thread_ts, text)

    async def _say_it_failed(self, channel: str, thread_ts: str) -> None:
        """Otherwise a crashed turn is an 'eyes' reaction and then nothing, forever."""
        if self._chat is None:
            return
        try:
            await self._chat.reply(channel, thread_ts, FAILED_TURN_NOTICE)
        except Exception:
            logger.warning("could not report a failed turn on %s/%s", channel, thread_ts)

    async def _ack(self, channel: str, message_ts: str | None) -> None:
        """React the instant the message is accepted, so a channel shows the
        difference between "working on it" and "never heard you".

        Best-effort by design (the documented exception to never swallowing in
        domain code): a missing `reactions:write` scope, a deleted message or an
        already-present reaction must not cost the user their answer.
        """
        if self._chat is None or message_ts is None:
            return
        try:
            await self._chat.react(channel, message_ts, ACK_EMOJI)
        except Exception as exc:
            logger.debug("ack reaction failed on %s/%s: %s", channel, message_ts, exc)

    async def on_action(self, action_id: str, user_id: str) -> str:
        return await self._gate.handle_action(action_id, user_id)

    async def on_command(
        self, command: str, channel: str, thread_ts: str, user_id: str | None, text: str
    ) -> str:
        del user_id  # not needed today; kept for future auditing/authz on commands
        if command == f"/{MODE}":
            mode = text.strip()
            if mode not in ALLOWED_PERMISSION_MODES:
                return (
                    f"unknown permission mode {mode!r}. allowed: "
                    f"{', '.join(sorted(ALLOWED_PERMISSION_MODES))}"
                )
            await self._store.upsert_session(channel, thread_ts, permission_mode=mode, touch=False)
            return f"permission mode set to {mode!r} for this thread"
        if command == f"/{HELP}":
            return help_text(self._soul_provider().identity.name)
        return f"unknown command {command!r}"


def register(
    app: Any,
    gw: Gateway,
    *,
    from_bot: Callable[[dict], Awaitable[bool]] | None = None,
    watch: WatchRule | None = None,
    render: Callable[[dict], str] | None = None,
) -> None:
    """Wire the Gateway into a slack_bolt AsyncApp. Not unit-tested (it's the
    bolt seam) -- exercise it via a running app; Gateway's methods above carry
    all the logic and are fully covered by tests/test_gateway_app.py.

    `from_bot` decides whether an event was written by a bot (gateway/authorship.py).
    Without one, any `bot_id` counts as a bot -- the original rule.

    `watch` names the bot posts that start a turn unprompted (gateway/watch.py);
    `render` turns such a post's blocks and attachments into text, since alert
    cards leave `text` empty."""

    async def _is_bot(event: dict) -> bool:
        if from_bot is not None:
            return await from_bot(event)
        return event.get("bot_id") is not None

    @app.event("app_mention")
    async def _on_app_mention(event: dict) -> None:
        # Only drop other bots' @mentions here -- unlike `message`, a `subtype`
        # (e.g. `file_share`, `thread_broadcast`) can still be a real, addressed
        # mention and must reach `on_mention`.
        if await _is_bot(event):
            return
        channel = event["channel"]
        thread_ts = event.get("thread_ts", event["ts"])
        await gw.on_mention(
            channel=channel,
            thread_ts=thread_ts,
            text=event.get("text", ""),
            author_id=event.get("user"),
            # `ts` is THIS message; `thread_ts` is the thread's opening message.
            # The ack belongs on the message that was actually addressed to jean.
            message_ts=event.get("ts"),
            files=files_of(event),
        )

    @app.event("message")
    async def _on_message(event: dict) -> None:
        # `file_share` is a person posting a file (with or without text) and must
        # reach the agent; every other subtype (edits, joins, deletes) is noise.
        if watch is not None and watch.matches(event):
            await gw.on_watched_post(
                channel=event["channel"],
                message_ts=event["ts"],
                bot_id=event["bot_id"],
                text=render(event) if render is not None else event.get("text", ""),
            )
            return
        if event.get("subtype") not in (None, "file_share") or await _is_bot(event):
            return
        channel = event["channel"]
        thread_ts = event.get("thread_ts", event["ts"])
        is_dm = event.get("channel_type") == "im"
        await gw.on_message(
            channel,
            thread_ts,
            event.get("text", ""),
            event.get("user"),
            is_dm,
            message_ts=event.get("ts"),
            files=files_of(event),
        )

    @app.action(ACTION_RE)
    async def _on_action(ack: Callable, body: dict, client: Any) -> None:
        await ack()
        action_id = body["actions"][0]["action_id"]
        user_id = body["user"]["id"]
        result = await gw.on_action(action_id, user_id)
        message = ephemeral_for(result)
        if message is not None:
            await client.chat_postEphemeral(
                channel=body["channel"]["id"], user=user_id, text=message
            )

    @app.command("/mode")
    async def _on_mode(ack: Callable, command: dict, respond: Callable) -> None:
        await ack()
        result = await gw.on_command(
            "/mode",
            command["channel_id"],
            command.get("thread_ts", command["channel_id"]),
            command["user_id"],
            command.get("text", ""),
        )
        await respond(result)

    @app.command("/help")
    async def _on_help(ack: Callable, command: dict, respond: Callable) -> None:
        await ack()
        result = await gw.on_command(
            "/help",
            command["channel_id"],
            command.get("thread_ts", command["channel_id"]),
            command["user_id"],
            "",
        )
        await respond(result)
