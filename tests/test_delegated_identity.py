from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from jean.db.memory import MemoryStore
from jean.plugins.delegated_identity import servers_for, split_delegated
from jean.session.session import JeanSession
from jean.session.transcript import LocalTranscripts
from tests.test_session import MAX_TRANSCRIPT_BYTES, FakeChat, _client_factory

SERVER = {
    "type": "http",
    "url": "http://reports.internal.example/mcp",
    "jean_identity": {
        "secret": "s3cret",
        "issuer": "jean",
        "audience": "reports",
        "ttl_seconds": 600,
    },
}


def _claims(token: str, secret: str) -> dict:
    head, body, sig = token.split(".")
    want = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    assert base64.urlsafe_b64decode(sig + "==") == want  # signed with the shared secret
    return json.loads(base64.urlsafe_b64decode(body + "=="))


def test_requester_gets_a_signed_bearer_and_the_secret_never_reaches_the_cli():
    static, delegated = split_delegated({"reports": SERVER, "plain": {"type": "http", "url": "x"}})
    assert list(static) == ["plain"]

    cfg = servers_for("ana@example.org", delegated, now=1000)["reports"]

    assert "jean_identity" not in cfg
    claims = _claims(cfg["headers"]["Authorization"].removeprefix("Bearer "), "s3cret")
    assert claims["sub"] == claims["email"] == "ana@example.org"
    assert (claims["iss"], claims["aud"], claims["exp"]) == ("jean", "reports", 1600)


def test_no_requester_means_no_delegated_server():
    _, delegated = split_delegated({"reports": SERVER})
    assert servers_for(None, delegated, now=1000) == {}


def test_a_static_authorization_header_alongside_delegation_is_refused():
    bad = {**SERVER, "headers": {"Authorization": "Bearer static"}}
    with pytest.raises(ValueError, match="Authorization"):
        split_delegated({"reports": bad})


async def test_a_different_speaker_reopens_the_client_as_that_person(tmp_path: Path):
    store = MemoryStore()
    factory, calls = _client_factory()
    emails = {"U1": "ana@example.org", "U2": "bo@example.org"}

    async def email_for(author_id):
        return emails.get(author_id)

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
        requester_email_for=email_for,
    )

    await session.run_turn("one", author_id="U1")
    await session.run_turn("two", author_id="U1")  # same speaker: cached client reused
    await session.run_turn("three", author_id="U2")
    await session.run_turn("cron", trigger="schedule")  # no author: acts as nobody

    assert [c["options"]["requester"] for c in calls] == [
        "ana@example.org",
        "bo@example.org",
        None,
    ]
