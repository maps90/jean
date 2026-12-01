from __future__ import annotations

from typing import Any

from jean.kb.store import GatewayCall


def http_gateway(url: str, token: str, *, timeout: float = 60.0) -> GatewayCall:
    """A GatewayCall over an MCP gateway's streamable-HTTP endpoint (`<url>/mcp`,
    stateless JSON responses), authenticated with a bearer token."""
    endpoint = url.rstrip("/") + "/mcp"

    async def call(name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        import aiohttp

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        }
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http,
            http.post(endpoint, json=payload, headers=headers) as resp,
        ):
            body = await resp.json(content_type=None)
        if not isinstance(body, dict) or "result" not in body:
            return False, str((body or {}).get("error") if isinstance(body, dict) else body)
        result = body["result"]
        text = "".join(c.get("text", "") for c in result.get("content") or [])
        return not result.get("isError", False), text

    return call
