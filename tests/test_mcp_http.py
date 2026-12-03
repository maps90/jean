from __future__ import annotations

from aiohttp import web
from aiohttp.test_utils import TestServer

from jean.plugins.mcp_http import HttpMcpClient, split_remote


class Upstream:
    """A remote MCP server with sessions, answering as JSON or as an event stream."""

    def __init__(self, *, sse: bool = False):
        self.sse, self.session, self.calls, self.auth = sse, 1, 0, set()
        self.tools = [{"name": "a", "inputSchema": {"type": "object"}}]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.auth.add(request.headers.get("Authorization"))
        body = await request.json()
        method = body["method"]
        if method == "initialize":
            return web.json_response(
                {"jsonrpc": "2.0", "id": body["id"], "result": {}},
                headers={"Mcp-Session-Id": str(self.session)},
            )
        if request.headers.get("Mcp-Session-Id") != str(self.session):
            return web.Response(status=404, text="unknown session")
        if "id" not in body:
            return web.Response(status=202)
        result = {"tools": self.tools}
        if method == "tools/call":
            self.calls += 1
            result = {"content": [{"type": "text", "text": "é" * 200_000}]}
        reply = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if not self.sse:
            return web.json_response(reply)
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        note = {"jsonrpc": "2.0", "method": "notifications/progress"}
        for frame in (note, reply):
            await resp.write(
                f"event: message\r\ndata: {web.json_response(frame).text}\r\n\r\n".encode()
            )
        return resp


async def _connect(upstream: Upstream) -> tuple[TestServer, HttpMcpClient]:
    app = web.Application()
    app.router.add_post("/mcp", upstream.handle)
    server = TestServer(app)
    await server.start_server()
    config = {"url": str(server.make_url("/mcp")), "headers": {"Authorization": "Bearer t"}}
    client = HttpMcpClient("gw", config)
    await client.refresh()
    return server, client


async def test_lists_and_calls_tools_over_json_and_event_streams():
    for sse in (False, True):
        upstream = Upstream(sse=sse)
        server, client = await _connect(upstream)
        assert [t["name"] for t in client.tools] == ["a"]
        result = await client.call("a", {})
        assert result == {"content": [{"type": "text", "text": "é" * 200_000}]}
        assert upstream.auth == {"Bearer t"}
        await server.close()


async def test_an_expired_session_is_renewed_and_an_outage_is_an_error_result():
    upstream = Upstream()
    server, client = await _connect(upstream)
    upstream.session = 2  # the server restarted
    assert "is_error" not in await client.call("a", {})
    assert upstream.calls == 1

    await server.close()
    assert (await client.call("a", {}))["is_error"] is True
    await client.refresh()
    assert [t["name"] for t in client.tools] == ["a"]  # kept through the outage


def test_only_the_legacy_transport_is_left_to_the_cli():
    clients, passthrough = split_remote(
        {"a": {"type": "http", "url": "u"}, "b": {"type": "sse", "url": "u"}}
    )
    assert [c.name for c in clients] == ["a"]
    assert list(passthrough) == ["b"]
