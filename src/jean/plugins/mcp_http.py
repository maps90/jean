from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import aiohttp

from jean.plugins.env_refs import expand_files
from jean.plugins.mcp_stdio import PROTOCOL_VERSION

logger = logging.getLogger(__name__)

# Longer than a stdio call's: gateways front slow work (rendering, large queries).
DEFAULT_CALL_TIMEOUT = 300.0
_HANDSHAKE_TIMEOUT = 30.0
REFRESH_SECONDS = 300.0


class _SessionExpired(Exception):
    """The server forgot our session id; a new handshake fixes it."""


class HttpMcpClient:
    """One remote (streamable HTTP) MCP server, called by jean on the agent's behalf.

    Handing the server's config to the CLI would put its bearer token on the CLI's
    command line, where any process can read it, and give the agent's shell a way to
    call the server without the approval hook. Here the token never leaves jean, and
    the only way to a tool is the tool.
    """

    def __init__(
        self, name: str, config: dict[str, Any], *, call_timeout: float = DEFAULT_CALL_TIMEOUT
    ) -> None:
        self._name = name
        self._url = str(config["url"])
        self._headers = {str(k): str(v) for k, v in (config.get("headers") or {}).items()}
        self._call_timeout = call_timeout
        self._connected = False
        self._session_id: str | None = None
        self._next_id = 0
        self._handshake_lock = asyncio.Lock()
        self._tools: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def tools(self) -> list[dict[str, Any]]:
        return self._tools

    async def refresh(self) -> None:
        """Connect if needed and re-list the tools. A failure keeps the last good list, so a
        server that is briefly down does not take its tools away from new threads."""
        try:
            if not self._connected:
                await self._handshake(stale=None)
            tools = await self._list_tools()
        except Exception as exc:  # noqa: BLE001 -- one bad server must not affect the rest
            logger.warning("mcp %s: could not list tools: %s", self._name, _describe(exc))
            return
        if len(tools) != len(self._tools):
            logger.info("mcp %s: %d tools", self._name, len(tools))
        self._tools = tools

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Same contract as McpClient.call: a failure is an `is_error` result."""
        params = {"name": tool, "arguments": arguments}
        try:
            result = await self._with_session("tools/call", params, self._call_timeout)
        except Exception as exc:  # noqa: BLE001 -- raising here would kill the whole turn
            text = f"{self._name}: {tool} failed: {_describe(exc)}"
            logger.warning("mcp call failed: %s", text)
            return {"content": [{"type": "text", "text": text}], "is_error": True}
        content = result.get("content", [])
        if result.get("isError"):
            return {"content": content, "is_error": True}
        return {"content": content}

    async def _list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        while True:
            page = await self._with_session("tools/list", params, _HANDSHAKE_TIMEOUT)
            tools += page.get("tools", [])
            if not page.get("nextCursor"):
                return tools
            params = {"cursor": page["nextCursor"]}

    async def _with_session(
        self, method: str, params: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        async with self._handshake_lock:  # never read the id halfway through a renewal
            used = self._session_id
        try:
            return await self._request(method, params, timeout)
        except _SessionExpired:
            # Only this is retried: the server refused the session before running
            # anything. Any other failure may have happened after the tool ran.
            await self._handshake(stale=used)
            return await self._request(method, params, timeout)

    async def _handshake(self, *, stale: str | None) -> None:
        async with self._handshake_lock:
            if self._connected and self._session_id != stale:
                return  # another caller already renewed it
            self._session_id = None
            await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "jean", "version": "1"},
                },
                _HANDSHAKE_TIMEOUT,
            )
            await self._post(
                {"jsonrpc": "2.0", "method": "notifications/initialized"}, None, _HANDSHAKE_TIMEOUT
            )
            self._connected = True

    async def _request(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        self._next_id += 1
        frame = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        reply = await self._post(frame, self._next_id, timeout)
        if reply is None:
            raise RuntimeError("the server closed the response without answering")
        if "error" in reply:
            raise RuntimeError(str(reply["error"]))
        return reply.get("result") or {}

    async def _post(
        self, frame: dict[str, Any], want_id: int | None, timeout: float
    ) -> dict[str, Any] | None:
        # Re-read file-backed credentials (VAR_FILE) on every call: they rotate.
        headers = {
            **{k: expand_files(v) for k, v in self._headers.items()},
            "Accept": "application/json, text/event-stream",
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        async with (
            # No read limit per line: an SSE event is one line and a result can be large.
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=timeout), read_bufsize=2**20
            ) as http,
            # A redirect could carry the bearer token to another host.
            http.post(self._url, json=frame, headers=headers, allow_redirects=False) as resp,
        ):
            if resp.status >= 300:
                body = (await resp.text())[:300]
                # 404 by the spec; some servers answer 400 and name the session.
                if "Mcp-Session-Id" in headers and (
                    resp.status == 404 or (resp.status == 400 and "session" in body.lower())
                ):
                    raise _SessionExpired(body)
                raise RuntimeError(f"HTTP {resp.status}: {body}")
            self._session_id = resp.headers.get("Mcp-Session-Id") or self._session_id
            if want_id is None:
                return None
            if resp.content_type == "text/event-stream":
                return await _reply_from_events(resp.content, want_id)
            return _matching(await resp.json(content_type=None), want_id)


async def _reply_from_events(stream: aiohttp.StreamReader, want_id: int) -> dict[str, Any] | None:
    """The reply to `want_id`; progress and log notifications before it are skipped."""
    buffer = b""
    data: list[bytes] = []
    async for chunk in stream.iter_any():
        *lines, buffer = (buffer + chunk).split(b"\n")
        for raw in lines:
            line = raw.rstrip(b"\r")
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))
            elif not line and data:
                reply = _matching(json.loads(b"\n".join(data)), want_id)
                data = []
                if reply is not None:
                    return reply
    return None


def _matching(body: Any, want_id: int) -> dict[str, Any] | None:
    frames = body if isinstance(body, list) else [body]
    return next((f for f in frames if isinstance(f, dict) and f.get("id") == want_id), None)


def _describe(exc: Exception) -> str:
    return "timed out" if isinstance(exc, TimeoutError) else f"{type(exc).__name__}: {exc}"


def split_remote(servers: dict[str, Any]) -> tuple[list[HttpMcpClient], dict[str, Any]]:
    """Remote servers jean calls itself, and those only the CLI can speak to (the old
    `sse` transport)."""
    clients: list[HttpMcpClient] = []
    passthrough: dict[str, Any] = {}
    for name, config in servers.items():
        if config.get("type", "http") in ("http", "streamable-http", "streamable_http"):
            clients.append(HttpMcpClient(name, config))
            continue
        logger.warning(
            "mcp %s: transport %r is handled by the CLI, so any credential in its config is "
            "visible to the agent. Use the http transport if the server has one.",
            name,
            config.get("type"),
        )
        passthrough[name] = config
    return clients, passthrough


async def keep_fresh(clients: list[HttpMcpClient], *, interval: float = REFRESH_SECONDS) -> None:
    """Background loop: pick up a server that was down at boot, and tools added since."""
    while True:
        await asyncio.sleep(interval)
        await asyncio.gather(*(client.refresh() for client in clients))
