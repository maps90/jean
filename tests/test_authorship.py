from __future__ import annotations

from jean.gateway.authorship import BotFilter

BOTS = {"UBOT"}


def _filter(calls: list[str], fail: bool = False) -> BotFilter:
    async def is_bot_user(user: str) -> bool:
        calls.append(user)
        if fail:
            raise RuntimeError("slack down")
        return user in BOTS

    return BotFilter(is_bot_user)


async def test_person_posting_through_an_app_is_human_and_cached():
    calls: list[str] = []
    f = _filter(calls)
    event = {"bot_id": "B1", "user": "UHUMAN", "text": "hi"}
    assert await f.from_bot(event) is False
    assert await f.from_bot(event) is False
    assert calls == ["UHUMAN"]


async def test_bot_posts_and_plain_messages_keep_their_old_classification():
    calls: list[str] = []
    f = _filter(calls)
    assert await f.from_bot({"user": "UHUMAN"}) is False  # no bot_id: no lookup
    assert await f.from_bot({"bot_id": "B1"}) is True  # bot with no user
    assert await f.from_bot({"bot_id": "B1", "user": "UBOT"}) is True  # a bot token's post
    assert calls == ["UBOT"]


async def test_failed_lookup_fails_closed_and_is_not_cached():
    calls: list[str] = []
    f = _filter(calls, fail=True)
    event = {"bot_id": "B1", "user": "UHUMAN"}
    assert await f.from_bot(event) is True
    assert await f.from_bot(event) is True
    assert calls == ["UHUMAN", "UHUMAN"]
