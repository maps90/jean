from __future__ import annotations

import json
from typing import Any

import pytest

from jean.kb.mcp import build_kb_mcp
from jean.kb.store import INDEX_TITLE, DriveKnowledgeBase, KnowledgeBaseError

FOLDER = "F1"


class FakeDrive:
    """A tiny Drive behind the gateway's gdrive/gdocs tool names."""

    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        self.calls.append((name, args))
        if name == "gdrive__search_files":
            q = args["q"]
            assert f"'{FOLDER}' in parents" in q  # never searches outside the KB
            files = list(self.docs.values())
            if "name = '" in q:
                want = q.split("name = '")[1].split("'")[0].replace("\\'", "'")
                files = [f for f in files if f["name"] == want]
            return True, json.dumps({"files": files})
        if name == "gdrive__create_file":
            assert args["parentId"] == FOLDER
            fid = f"d{len(self.docs) + 1}"
            self.docs[fid] = {
                "id": fid,
                "name": args["name"],
                "html": args["content"],
                "webViewLink": f"https://docs.example/{fid}",
                "modifiedTime": "2026-12-01T00:00:00Z",
            }
            return True, json.dumps(self.docs[fid])
        if name == "gdrive__update_file_content":
            self.docs[args["fileId"]]["html"] = args["content"]
            return True, json.dumps(self.docs[args["fileId"]])
        if name == "gdocs__get_document":
            return True, self.docs[args["documentId"]]["html"]
        return False, f"unexpected tool {name}"


async def test_write_creates_then_replaces_and_keeps_the_index_current():
    drive = FakeDrive()
    kb = DriveKnowledgeBase(drive, FOLDER)

    first = await kb.write("ClickHouse appointment queries", "<p>v1</p>")
    second = await kb.write("ClickHouse appointment queries", "<p>v2</p>")
    assert first["created"] and not second["created"]
    assert await kb.read("ClickHouse appointment queries") == "<p>v2</p>"

    index = next(d for d in drive.docs.values() if d["name"] == INDEX_TITLE)
    assert "ClickHouse appointment queries" in index["html"]
    assert sum(1 for d in drive.docs.values() if d["name"] == INDEX_TITLE) == 1


async def test_write_refuses_the_index_and_empty_content():
    kb = DriveKnowledgeBase(FakeDrive(), FOLDER)
    with pytest.raises(KnowledgeBaseError):
        await kb.write(INDEX_TITLE, "<p>x</p>")
    with pytest.raises(KnowledgeBaseError):
        await kb.write("Topic", "   ")


async def test_kb_tools_report_links():
    drive = FakeDrive()
    _server, names, tools = build_kb_mcp(DriveKnowledgeBase(drive, FOLDER))
    assert names == ["mcp__jean_kb__kb_search", "mcp__jean_kb__kb_read", "mcp__jean_kb__kb_write"]
    write = next(t for t in tools if t.name == "kb_write")
    out = await write.handler({"title": "Staging 404s", "html": "<p>fix</p>"})
    assert "created Staging 404s: https://docs.example/" in out["content"][0]["text"]


async def test_kb_hint_lists_matching_topics_and_skips_empty_messages():
    from jean.kb.hints import kb_hint, keywords

    drive = FakeDrive()
    kb = DriveKnowledgeBase(drive, FOLDER)
    await kb.write("ClickHouse appointment queries", "<p>sql</p>")

    # The fake matches only exact names, so point the lookup at that.
    async def search_any(terms, limit=5):
        return [{"title": "ClickHouse appointment queries", "link": "https://docs.example/d1"}]

    kb.search_any = search_any  # type: ignore[method-assign]
    hint = kb_hint(kb)
    block = await hint("<@U1> how many appointments per facility from clickhouse?")
    assert block and "<kb-hits>" in block and "ClickHouse appointment queries" in block
    assert await hint("ok thx") is None
    assert "appointments" in keywords("how many appointments per facility")
    assert "<@U1>" not in " ".join(keywords("<@U1> hello facility"))
