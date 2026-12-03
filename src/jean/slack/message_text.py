from __future__ import annotations

from typing import Any


def message_text(raw: dict[str, Any]) -> str:
    """What a person sees in a Slack message, as text.

    `text` alone is not that. Alerting tools put everything in `attachments` or
    `blocks` and leave `text` empty or as a one-line notification, and this app's own
    long answers carry only a shortened copy there. A person's `text` is complete, so
    their blocks (the same words again, as rich text) are only used when it is empty.
    """
    text = str(raw.get("text") or "")
    if raw.get("bot_id") or not text:
        blocks = _blocks_text(raw.get("blocks"))
        if len(blocks) > len(text):
            text = blocks
    parts = [text, *(_attachment_text(a) for a in raw.get("attachments") or [])]
    return "\n".join(p for p in parts if p)


def _attachment_text(att: Any) -> str:
    if not isinstance(att, dict):
        return ""
    lines = [str(att.get(k) or "") for k in ("pretext", "title", "title_link", "text")]
    for f in att.get("fields") or []:
        if isinstance(f, dict):
            lines.append(f"{f.get('title') or ''}: {f.get('value') or ''}")
    lines.append(_blocks_text(att.get("blocks")))
    return "\n".join(line for line in lines if line) or str(att.get("fallback") or "")


def _blocks_text(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    return "\n".join(t for b in blocks if (t := _block_text(b)))


def _block_text(block: Any) -> str:
    if not isinstance(block, dict):
        return ""
    if block.get("type") == "rich_text":
        return "\n".join(t for e in block.get("elements") or [] if (t := _rich_text(e)))
    parts = [_text_of(block.get("text"))]
    parts += [_text_of(f) for f in block.get("fields") or []]
    if block.get("type") == "context":  # not `actions`: button labels are not content
        parts += [_text_of(e) for e in block.get("elements") or []]
    return "\n".join(p for p in parts if p)


def _text_of(value: Any) -> str:
    """A text object, or the bare string a `markdown` block carries."""
    if isinstance(value, dict):
        value = value.get("text")
    return value if isinstance(value, str) else ""


def _rich_text(element: Any) -> str:
    if not isinstance(element, dict):
        return ""
    if isinstance(element.get("elements"), list):
        sep = "\n" if element.get("type") == "rich_text_list" else ""
        return sep.join(_rich_text(e) for e in element["elements"])
    match element.get("type"):
        case "user":
            return f"<@{element.get('user_id')}>"
        case "channel":
            return f"<#{element.get('channel_id')}>"
        case "emoji":
            return f":{element.get('name')}:"
        case "link":
            label, url = element.get("text"), str(element.get("url") or "")
            return f"{label} ({url})" if label else url
    return str(element.get("text") or "")
