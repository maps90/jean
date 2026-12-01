from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

# (tool name, arguments) -> (ok, text). The gateway's tool result, flattened.
GatewayCall = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]

INDEX_TITLE = "KB Index"
_DOC = "application/vnd.google-apps.document"
_MAX_TITLE = 120


class KnowledgeBaseError(RuntimeError):
    """A KB operation the gateway refused, or a request this KB will not do."""


def _quote(value: str) -> str:
    """Escape a value for a Drive query string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class DriveKnowledgeBase:
    """A knowledge base of Google Docs in ONE Drive folder, reached through an MCP
    gateway's `gdrive__*` tools: one Doc per topic, plus an index Doc kept current
    on every write.

    The folder is fixed at construction from config, never taken from the model.
    That is what lets kb_write skip the approval gate: it can create or replace a
    Doc in this folder and nowhere else, so the worst a bad write does is a wrong
    KB page -- visible in the index, versioned by Drive, and reported in Slack.
    """

    def __init__(self, call: GatewayCall, folder_id: str) -> None:
        if not folder_id:
            raise ValueError("folder_id is required")
        self._call = call
        self._folder = folder_id

    async def _files(self, extra_q: str, page_size: int = 100) -> list[dict[str, Any]]:
        q = f"'{_quote(self._folder)}' in parents and trashed = false and mimeType = '{_DOC}'"
        if extra_q:
            q = f"{q} and ({extra_q})"
        out: list[dict[str, Any]] = []
        token = ""
        while True:
            args: dict[str, Any] = {"q": q, "pageSize": page_size}
            if token:
                args["pageToken"] = token
            ok, text = await self._call("gdrive__search_files", args)
            if not ok:
                raise KnowledgeBaseError(f"Drive search failed: {text[:300]}")
            body = json.loads(text or "{}")
            out.extend(body.get("files") or [])
            token = body.get("nextPageToken") or ""
            if not token:
                return out

    async def _find(self, title: str) -> dict[str, Any] | None:
        hits = await self._files(f"name = '{_quote(title)}'", page_size=5)
        return hits[0] if hits else None

    async def search(self, query: str, limit: int = 10) -> list[dict[str, str]]:
        term = _quote(query.strip())
        if not term:
            raise KnowledgeBaseError("query is empty")
        hits = await self._files(f"name contains '{term}' or fullText contains '{term}'")
        return [
            {
                "title": h.get("name", ""),
                "link": h.get("webViewLink", ""),
                "updated": h.get("modifiedTime", ""),
            }
            for h in hits
            if h.get("name") != INDEX_TITLE
        ][:limit]

    async def search_any(self, terms: list[str], limit: int = 5) -> list[dict[str, str]]:
        """Topics whose title or text contains ANY of the terms."""
        clauses = [
            f"name contains '{_quote(t)}' or fullText contains '{_quote(t)}'" for t in terms if t
        ]
        if not clauses:
            return []
        hits = await self._files(" or ".join(clauses), page_size=limit + 1)
        return [
            {"title": h.get("name", ""), "link": h.get("webViewLink", "")}
            for h in hits
            if h.get("name") != INDEX_TITLE
        ][:limit]

    async def read(self, title: str) -> str | None:
        found = await self._find(title)
        if found is None:
            return None
        ok, text = await self._call("gdocs__get_document", {"documentId": found["id"]})
        if not ok:
            raise KnowledgeBaseError(f"could not read {title!r}: {text[:300]}")
        return text

    async def write(self, title: str, html: str) -> dict[str, Any]:
        """Create the topic's Doc, or replace its whole content, then refresh the index."""
        title = " ".join(title.split())
        if not title or len(title) > _MAX_TITLE:
            raise KnowledgeBaseError(f"title must be 1-{_MAX_TITLE} characters")
        if title == INDEX_TITLE:
            raise KnowledgeBaseError("the index is maintained automatically")
        if not html.strip():
            raise KnowledgeBaseError("content is empty")
        doc = await self._upsert(title, html)
        await self.rebuild_index()
        return doc

    async def _upsert(self, title: str, html: str) -> dict[str, Any]:
        found = await self._find(title)
        if found is None:
            ok, text = await self._call(
                "gdrive__create_file",
                {
                    "name": title,
                    "content": html,
                    "mimeType": "text/html",
                    "convertTo": "document",
                    "parentId": self._folder,
                },
            )
            created = True
        else:
            # Uploading HTML onto a native Doc replaces its body (Drive converts it).
            ok, text = await self._call(
                "gdrive__update_file_content",
                {"fileId": found["id"], "content": html, "mimeType": "text/html"},
            )
            created = False
        if not ok:
            raise KnowledgeBaseError(f"could not write {title!r}: {text[:300]}")
        body = json.loads(text or "{}")
        return {
            "title": title,
            "id": body.get("id") or (found or {}).get("id", ""),
            "link": body.get("webViewLink") or (found or {}).get("webViewLink", ""),
            "created": created,
        }

    async def rebuild_index(self) -> dict[str, Any]:
        docs = sorted(
            (d for d in await self._files("") if d.get("name") != INDEX_TITLE),
            key=lambda d: d.get("name", "").lower(),
        )
        rows = "".join(
            f'<tr><td><a href="{escape(d.get("webViewLink", ""))}">{escape(d.get("name", ""))}</a>'
            f"</td><td>{escape(d.get('modifiedTime', '')[:10])}</td></tr>"
            for d in docs
        )
        html = (
            f"<h1>{INDEX_TITLE}</h1><p>{len(docs)} topic(s). Maintained automatically; "
            "edit the topic documents, not this page.</p>"
            f"<table><tr><th>Topic</th><th>Last updated</th></tr>{rows}</table>"
        )
        return await self._upsert(INDEX_TITLE, html)
