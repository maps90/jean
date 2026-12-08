from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

CHANNEL_ID_RE = re.compile(r"^[CG][A-Z0-9]{6,}$")
BOT_ID_RE = re.compile(r"^B[A-Z0-9]{6,}$")

# Prepended to a watched post's turn, so the persona can tell an alert it should
# triage on its own from a person talking to it.
WATCHED_POST_TAG = "watched-post"
_WATCHED_TAG_RE = re.compile(rf"<\s*{WATCHED_POST_TAG}\b[^>]*>", re.IGNORECASE)


@dataclass(frozen=True)
class WatchRule:
    """Which bot posts start a turn with nobody mentioning the agent.

    An alerting bot opens one thread per incident, and the agent should answer
    there unprompted. Only the opening post counts: repeats land as thread
    replies and a resolve edits the card (a `message_changed` subtype), so one
    incident costs one turn. Both lists must be set; an empty rule watches
    nothing, so a half-configured deployment stays silent instead of answering
    every bot in a channel.
    """

    channels: frozenset[str] = frozenset()
    bot_ids: frozenset[str] = frozenset()

    def matches(self, event: dict[str, Any]) -> bool:
        if not self.channels or not self.bot_ids:
            return False
        if event.get("channel") not in self.channels:
            return False
        if event.get("bot_id") not in self.bot_ids:
            return False
        if event.get("subtype") not in (None, "bot_message"):
            return False
        thread_ts = event.get("thread_ts")
        return thread_ts is None or thread_ts == event.get("ts")


def watched_turn_text(channel: str, bot_id: str, text: str) -> str:
    """The turn the agent gets for a watched post. Any lookalike tag inside the
    post itself is removed, so the envelope is always the one the gateway wrote."""
    body = _WATCHED_TAG_RE.sub("", text)
    return f'<{WATCHED_POST_TAG} channel="{channel}" bot="{bot_id}"/>\n\n{body}'


def strip_watched_tag(text: str) -> str:
    """A person must not be able to dress their own message up as a watched post."""
    return _WATCHED_TAG_RE.sub("", text)
