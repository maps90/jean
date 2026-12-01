from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable

from jean.kb.store import DriveKnowledgeBase

logger = logging.getLogger("jean.kb")

# text -> a context block to put in front of the message, or None.
KbHint = Callable[[str], Awaitable[str | None]]

_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{3,}")
_STOP = frozenset(
    [
        "about",
        "after",
        "again",
        "also",
        "anya",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "can't",
        "could",
        "damian",
        "does",
        "doing",
        "done",
        "dont",
        "down",
        "each",
        "from",
        "have",
        "having",
        "here",
        "into",
        "itself",
        "just",
        "more",
        "most",
        "much",
        "need",
        "only",
        "other",
        "ours",
        "please",
        "same",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "very",
        "want",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "would",
        "your",
        "yours",
        "tolong",
        "bisa",
        "yang",
        "untuk",
        "dengan",
        "dari",
        "juga",
        "sudah",
        "belum",
        "kenapa",
        "gimana",
        "tidak",
    ]
)


def keywords(text: str, limit: int = 6) -> list[str]:
    """The message's most distinctive words: long, not stop words, de-duplicated."""
    text = re.sub(r"<[^>]+>", " ", text)  # Slack mentions, links, envelopes
    seen: dict[str, None] = {}
    for w in _WORD.findall(text):
        lw = w.lower().strip(".-")
        if lw not in _STOP and len(lw) >= 4:
            seen.setdefault(lw, None)
    return sorted(seen, key=len, reverse=True)[:limit]


def kb_hint(kb: DriveKnowledgeBase, *, timeout: float = 3.0) -> KbHint:
    """Look the message up in the KB before the agent sees it, so checking the KB
    does not depend on the model remembering to. Titles and links only -- the
    agent opens a page with kb_read when it is relevant. Best-effort: a slow or
    failing Drive search never delays or breaks the turn by more than `timeout`.
    """

    async def hint(text: str) -> str | None:
        terms = keywords(text)
        if not terms:
            return None
        try:
            hits = await asyncio.wait_for(kb.search_any(terms), timeout)
        except Exception:  # noqa: BLE001 -- see docstring
            logger.info("KB lookup skipped (%s)", ", ".join(terms))
            return None
        if not hits:
            return None
        lines = "\n".join(f"- {h['title']} {h['link']}" for h in hits)
        return (
            "<kb-hits>\nYour knowledge base has pages that may answer this. "
            "kb_read the relevant one before answering; ignore them if they do not fit.\n"
            f"{lines}\n</kb-hits>"
        )

    return hint
