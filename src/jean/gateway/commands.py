from __future__ import annotations

import re
from dataclasses import dataclass

# Typed in the thread as a message (`@agent /stop`), not as a Slack slash command:
# Slack sends no thread with a slash command, so one cannot act on a thread.
STOP = "stop"
ONE_ON_ONE = "1-on-1"
MODE = "mode"
HELP = "help"

_NAMES = {STOP: STOP, ONE_ON_ONE: ONE_ON_ONE, "1on1": ONE_ON_ONE, MODE: MODE, HELP: HELP}
_COMMAND_RE = re.compile(r"^/([a-z0-9-]+)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class Command:
    name: str
    args: str = ""


def parse_command(text: str, bot_id: str) -> Command | None:
    """The command in `text`, or None for an ordinary message.

    The agent's own mention is dropped first, so `<@BOT> /stop` and a DM's bare
    `/stop` read the same. Only known names count: `/var/log is full` is a
    message about a path, and goes to the model like any other.
    """
    body = re.sub(rf"<@{re.escape(bot_id)}(?:\|[^>]+)?>", " ", text).strip()
    match = _COMMAND_RE.match(body)
    if match is None:
        return None
    name = _NAMES.get(match.group(1).lower())
    if name is None:
        return None
    return Command(name=name, args=(match.group(2) or "").strip())
