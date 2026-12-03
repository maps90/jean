from __future__ import annotations

from aiohttp import web
from aiohttp.test_utils import TestServer

from jean.approval.risk import Risk, classify_risk
from jean.usage import build_usage_mcp, describe_usage

P = "anthropic-ratelimit-unified-"


def test_describes_each_window():
    headers = {
        f"{P}5h-utilization": "0.25",
        f"{P}5h-reset": "7260",
        f"{P}7d-utilization": "1.0",
        f"{P}7d-status": "rejected",
        f"{P}status": "rejected",
    }
    assert describe_usage(headers, now=0) == (
        "5-hour: 25% used, 75% left, resets Thu 01 Jan 02:01 UTC (in 2h 1m)\n"
        "Weekly: 100% used, 0% left [rejected]\n"
        "Requests are being refused right now."
    )
    assert describe_usage({}, now=0) is None


async def test_reads_the_numbers_even_from_a_429():
    seen = []

    async def handle(request: web.Request) -> web.Response:
        seen.append(request.headers["Authorization"])
        return web.Response(status=429, headers={f"{P}5h-utilization": "1"})

    app = web.Application()
    app.router.add_post("/", handle)
    async with TestServer(app) as server:
        _server, usage = build_usage_mcp("tok", "m", url=str(server.make_url("/")))
        result = await usage.handler({})
    assert result == {"content": [{"type": "text", "text": "5-hour: 100% used, 0% left"}]}
    assert seen == ["Bearer tok"]


def test_asking_needs_no_approval():
    assert classify_risk("mcp__jean_usage__claude_usage", {}) is Risk.SAFE
