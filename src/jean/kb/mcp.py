from __future__ import annotations

from typing import Any

from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server, tool

from jean.kb.store import DriveKnowledgeBase, KnowledgeBaseError


def build_kb_mcp(kb: DriveKnowledgeBase) -> tuple[Any, list[str], list[SdkMcpTool]]:
    """The in-process `jean_kb` server. Allow-listed (no approval gate) because
    every write is confined to the KB folder fixed in config."""

    def _text(text: str, *, error: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
        if error:
            out["is_error"] = True
        return out

    async def _search(args: dict[str, Any]) -> dict[str, Any]:
        try:
            hits = await kb.search(str(args["query"]), int(args.get("limit") or 10))
        except KnowledgeBaseError as exc:
            return _text(str(exc), error=True)
        if not hits:
            return _text("no KB topics match")
        return _text("\n".join(f"- {h['title']} ({h['updated'][:10]}) {h['link']}" for h in hits))

    async def _read(args: dict[str, Any]) -> dict[str, Any]:
        try:
            text = await kb.read(str(args["title"]))
        except KnowledgeBaseError as exc:
            return _text(str(exc), error=True)
        return _text(text if text is not None else "no KB topic with that exact title")

    async def _write(args: dict[str, Any]) -> dict[str, Any]:
        try:
            doc = await kb.write(str(args["title"]), str(args["html"]))
        except KnowledgeBaseError as exc:
            return _text(str(exc), error=True)
        verb = "created" if doc["created"] else "updated"
        return _text(f"{verb} {doc['title']}: {doc['link']}")

    tools = [
        tool(
            "kb_search",
            "Search this agent's knowledge base (Google Docs) by title and full text. "
            "Check it before answering a question the team may have asked before.",
            {
                "type": "object",
                "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
                "required": ["query"],
            },
        )(_search),
        tool(
            "kb_read",
            "Read one KB topic by its exact title (from kb_search).",
            {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]},
        )(_read),
        tool(
            "kb_write",
            "Create a KB topic, or REPLACE an existing topic's whole content, as a Google Doc "
            "in the KB folder; the KB Index updates itself. Pass the complete page as HTML "
            "(h1/h2, p, ul/ol, table, pre/code). To extend a topic, kb_read it first and "
            "write back the merged page. Runs without approval: it can only write the KB.",
            {
                "type": "object",
                "properties": {"title": {"type": "string"}, "html": {"type": "string"}},
                "required": ["title", "html"],
            },
        )(_write),
    ]
    server = create_sdk_mcp_server("jean_kb", tools=tools)
    return server, [f"mcp__jean_kb__{t.name}" for t in tools], tools
