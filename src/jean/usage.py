"""How much of the Claude subscription is left, read by jean so the agent needs no token.

The subscription's usage endpoint wants a scope `claude setup-token` does not grant, but
every inference response carries the numbers as headers. So this sends the smallest
request there is and reads them.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import aiohttp
from claude_agent_sdk import SdkMcpTool, create_sdk_mcp_server, tool

API_URL = "https://api.anthropic.com/v1/messages"
_PREFIX = "anthropic-ratelimit-unified-"
_WINDOWS = {
    "5h": "5-hour",
    "7d": "Weekly",
    "7d_opus": "Weekly (Opus)",
    "7d_sonnet": "Weekly (Sonnet)",
}


def describe_usage(headers: Mapping[str, str], *, now: float) -> str | None:
    """One line per limit window, or None when the response named none."""
    h = {k.lower(): v for k, v in headers.items()}
    lines = []
    for key in sorted(h):
        match = re.fullmatch(re.escape(_PREFIX) + r"(.+)-utilization", key)
        if not match:
            continue
        window = match[1]
        used = round(float(h[key]) * 100)
        line = f"{_WINDOWS.get(window, window)}: {used}% used, {100 - used}% left"
        reset = h.get(f"{_PREFIX}{window}-reset")
        if reset:
            minutes = max(0, int(reset) - int(now)) // 60
            at = datetime.fromtimestamp(int(reset), UTC)
            line += f", resets {at:%a %d %b %H:%M} UTC (in {minutes // 60}h {minutes % 60}m)"
        status = h.get(f"{_PREFIX}{window}-status", "allowed")
        lines.append(line if status == "allowed" else f"{line} [{status}]")
    if not lines:
        return None
    if h.get(f"{_PREFIX}status", "allowed") != "allowed":
        lines.append("Requests are being refused right now.")
    if h.get(f"{_PREFIX}overage-status") == "rejected":
        lines.append("Extra usage is off: at 100% the agent stops until the window resets.")
    return "\n".join(lines)


def build_usage_mcp(token: str, model: str, *, url: str = API_URL) -> tuple[Any, SdkMcpTool]:
    async def _usage(_args: dict[str, Any]) -> dict[str, Any]:
        request = {
            "model": model,
            "max_tokens": 1,
            # Subscription tokens are accepted only for Claude Code traffic.
            "system": "You are Claude Code, Anthropic's official CLI for Claude.",
            "messages": [{"role": "user", "content": "hi"}],
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
        }
        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http,
                http.post(url, json=request, headers=headers) as resp,
            ):
                # Status ignored on purpose: a 429 at the limit still carries the numbers.
                text = describe_usage(resp.headers, now=time.time())
                failure = f"HTTP {resp.status} carried no usage numbers"
        except (aiohttp.ClientError, TimeoutError) as exc:
            text, failure = None, f"could not reach the API: {type(exc).__name__}"
        if text is None:
            return {"content": [{"type": "text", "text": failure}], "is_error": True}
        return {"content": [{"type": "text", "text": text}]}

    usage = tool(
        "claude_usage",
        "How much of this agent's Claude subscription is used and left, and when each limit "
        "resets. Always a fresh reading. Use this rather than any skill or script that reads "
        "the Claude token: the shell does not have it. Agents on one account share the limit.",
        {},
    )(_usage)
    return create_sdk_mcp_server("jean_usage", tools=[usage]), usage
