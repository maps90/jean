from __future__ import annotations

from pathlib import Path

import pytest

from jean.gateway.app import files_of
from jean.ports import ChatReadError, FileRef, Message
from jean.slack.client import SlackSurface
from jean.slack.mcp import parse_permalink
from jean.slack.render import render_messages


class FakeWeb:
    token = "xoxb-test"

    def __init__(self, file: dict):
        self._file = file

    async def files_info(self, **kwargs):
        return {"file": self._file}


async def test_download_file_saves_under_dest_with_the_bot_token(tmp_path):
    seen = {}

    async def fetch(url, token):
        seen["url"], seen["token"] = url, token
        return b"hello"

    web = FakeWeb(
        {"id": "F1", "name": "../../etc/passwd", "size": 5, "url_private_download": "https://f/1"}
    )
    path, ref = await SlackSurface(web, fetch=fetch).download_file("F1", str(tmp_path))
    # The user-chosen name cannot walk out of the download directory.
    assert Path(path) == tmp_path / "F1" / "passwd"
    assert Path(path).read_bytes() == b"hello"
    assert seen == {"url": "https://f/1", "token": "xoxb-test"}
    assert ref == FileRef(id="F1", name="../../etc/passwd", size=5)


async def test_download_file_refuses_oversized_files(tmp_path):
    async def fetch(url, token):  # pragma: no cover - must not be reached
        raise AssertionError("fetched")

    web = FakeWeb({"id": "F1", "name": "big.bin", "size": 10**10, "url_private_download": "u"})
    with pytest.raises(ChatReadError):
        await SlackSurface(web, fetch=fetch).download_file("F1", str(tmp_path))


def test_parse_permalink_handles_top_level_and_thread_links():
    base = "https://x.slack.com/archives/C0ABC/p1700000000123456"
    assert parse_permalink(base) == ("C0ABC", "1700000000.123456", None)
    assert parse_permalink(base + "?thread_ts=1699999999.000100&cid=C0ABC") == (
        "C0ABC",
        "1700000000.123456",
        "1699999999.000100",
    )
    assert parse_permalink("https://example.test/nope") is None


def test_render_shows_file_ids_so_the_agent_can_download_them():
    msg = Message(
        ts="1.0", user="U1", text="see attached", files=(FileRef("F9", "q.xlsx", "x/y", 3),)
    )
    assert "[file id=F9 name='q.xlsx' type=x/y size=3]" in render_messages([msg])


def test_files_of_reads_event_files():
    event = {
        "subtype": "file_share",
        "files": [{"id": "F1", "name": "a.pdf", "mimetype": "application/pdf", "size": 2}],
    }
    assert files_of(event) == (FileRef("F1", "a.pdf", "application/pdf", 2),)
