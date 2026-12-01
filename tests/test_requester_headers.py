from __future__ import annotations

from pathlib import Path

from jean.db.memory import MemoryStore
from jean.plugins.requester_headers import Requester, servers_for, split_per_requester
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts
from tests.test_session import MAX_TRANSCRIPT_BYTES, FakeChat, _client_factory

GATEWAY = {
    "type": "http",
    "url": "https://gateway.internal.example/mcp",
    "headers": {
        "Authorization": "Bearer client-token",
        "X-Slack-User": "{{slack.user_id}}",
        "X-Slack-Email": "{{slack.user_email}}",
    },
}


def test_headers_are_filled_per_requester_and_static_servers_are_left_alone():
    static, per = split_per_requester({"gateway": GATEWAY, "plain": {"type": "http", "url": "x"}})
    assert list(static) == ["plain"]

    cfg = servers_for(Requester("U1", "ana@example.org"), per)["gateway"]
    assert cfg["headers"] == {
        "Authorization": "Bearer client-token",
        "X-Slack-User": "U1",
        "X-Slack-Email": "ana@example.org",
    }
    assert servers_for(Requester("U2", None), per)["gateway"]["headers"]["X-Slack-Email"] == ""


def test_no_requester_means_no_per_requester_server():
    _, per = split_per_requester({"gateway": GATEWAY})
    assert servers_for(None, per) == {}


async def test_a_different_speaker_reopens_the_client_for_that_person(tmp_path: Path):
    store = MemoryStore()
    factory, calls = _client_factory()

    async def requester_for(author_id):
        return Requester(author_id, f"{author_id.lower()}@example.org") if author_id else None

    session = JeanSession(
        "C1",
        "111.0",
        store=store,
        chat=FakeChat(),
        options_factory=lambda resume, mode=None, requester=None: {"requester": requester},
        client_factory=factory,
        transcripts=store,
        local=LocalTranscripts(cli_home=tmp_path, cwd=Path("/w")),
        max_transcript_bytes=MAX_TRANSCRIPT_BYTES,
        requester_for=requester_for,
    )

    await session.run_turn("one", author_id="U1")
    await session.run_turn("two", author_id="U1")  # same speaker: cached client reused
    await session.run_turn("three", author_id="U2")
    await session.run_turn("cron", trigger="schedule")  # no author: serves nobody

    assert [c["options"]["requester"] for c in calls] == [
        Requester("U1", "u1@example.org"),
        Requester("U2", "u2@example.org"),
        None,
    ]
