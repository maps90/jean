from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

logger = logging.getLogger("jean.gateway")

# user id -> is that Slack user a bot?
IsBotUser = Callable[[str], Awaitable[bool]]


class BotFilter:
    """Decides whether a Slack message event was written by a bot.

    `bot_id` alone is not proof. A message a PERSON posts through an app with
    their own user token (an MCP gateway replying "as you", a workflow) carries
    that app's `bot_id` AND the person's `user` id. Dropping every `bot_id`
    silently ignored those people. So: no `bot_id` -> human; `bot_id` with no
    `user` -> bot; `bot_id` with a `user` -> ask Slack whether that user is a
    bot. A bot token's own posts carry the bot's user id, so agents still never
    answer each other or themselves.

    Lookups are cached per worker (a user's bot-ness does not change). A failed
    lookup fails closed -- treated as a bot and not cached -- which is exactly
    the behaviour before this existed, so an outage cannot open a reply loop.
    """

    def __init__(self, is_bot_user: IsBotUser) -> None:
        self._is_bot_user = is_bot_user
        self._cache: dict[str, bool] = {}

    async def from_bot(self, event: dict[str, Any]) -> bool:
        if event.get("bot_id") is None:
            return False
        user = event.get("user")
        if not user:
            return True
        if user in self._cache:
            return self._cache[user]
        try:
            is_bot = await self._is_bot_user(str(user))
        except Exception:  # noqa: BLE001 -- fail closed, see class docstring
            logger.warning("could not tell whether %s is a bot; ignoring the message", user)
            return True
        self._cache[user] = is_bot
        return is_bot
