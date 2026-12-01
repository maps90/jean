from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any

# A remote MCP server that must act AS the person who asked, not as jean.
#
# Every other remote server carries one static credential, read from env at boot:
# whoever talks to jean, the server sees jean. That is right for a gateway jean owns,
# and wrong for a server that enforces its own per-user permissions -- a BI tool with
# row-level security, say. Behind a shared credential every Slack user would read
# with the same rights and every object they create would belong to the bot.
#
# Opting in is one block on the server's config:
#
#     "reports": {
#       "type": "http",
#       "url": "http://reports-mcp.internal.example:5008/mcp",
#       "jean_identity": {
#         "secret": "${REPORTS_MCP_JWT_SECRET}",
#         "issuer": "jean",
#         "audience": "reports-mcp",
#         "ttl_seconds": 3600
#       }
#     }
#
# jean then signs a short-lived HS256 JWT per turn whose `sub` and `email` are the
# Slack author's email, and sends it as the bearer. The server verifies the
# signature with the same secret and resolves its own user from the claims; jean
# decides nothing about what that user may do.
#
# Fail closed: a turn with no resolvable author (a schedule firing, a user with no
# email on their Slack profile) gets NO delegated server at all -- never the
# server under some fallback identity.
IDENTITY_KEY = "jean_identity"


@dataclass(frozen=True)
class DelegatedServer:
    config: dict[str, Any]  # the server's config without the jean_identity block
    secret: str
    issuer: str
    audience: str
    ttl_seconds: int


def split_delegated(
    remote: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, DelegatedServer]]:
    """Separate the servers that act as the requester from the static ones.

    The jean_identity block is stripped from the config handed to the CLI: it holds
    the signing secret, and the CLI has no use for it."""
    static: dict[str, dict[str, Any]] = {}
    delegated: dict[str, DelegatedServer] = {}
    for name, cfg in remote.items():
        ident = cfg.get(IDENTITY_KEY)
        if ident is None:
            static[name] = cfg
            continue
        if not isinstance(ident, dict) or not ident.get("secret"):
            raise ValueError(f"MCP server {name!r}: {IDENTITY_KEY} needs a non-empty 'secret'")
        if "Authorization" in (cfg.get("headers") or {}):
            # Two credentials on one connection, and which one the server honours is
            # up to the server. Refuse rather than guess.
            raise ValueError(
                f"MCP server {name!r}: {IDENTITY_KEY} sets the Authorization header "
                "itself; remove the static one"
            )
        delegated[name] = DelegatedServer(
            config={k: v for k, v in cfg.items() if k != IDENTITY_KEY},
            secret=str(ident["secret"]),
            issuer=str(ident.get("issuer", "jean")),
            audience=str(ident.get("audience", name)),
            ttl_seconds=int(ident.get("ttl_seconds", 3600)),
        )
    return static, delegated


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def mint_jwt(*, secret: str, email: str, issuer: str, audience: str, ttl: int, now: int) -> str:
    """HS256, stdlib only. `sub` AND `email` both carry the email so the server can
    resolve a user from whichever claim it reads."""
    header = {"alg": "HS256", "typ": "JWT"}
    claims = {
        "iss": issuer,
        "aud": audience,
        "sub": email,
        "email": email,
        "iat": now,
        "nbf": now,
        "exp": now + ttl,
    }
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, claims)
    )
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def servers_for(
    email: str | None, delegated: dict[str, DelegatedServer], *, now: int
) -> dict[str, dict[str, Any]]:
    """The delegated servers' configs for one requester, each with its own bearer.

    Empty when there is no requester: those servers are simply absent from the
    session, so the agent cannot call them as anybody."""
    if not email:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, server in delegated.items():
        token = mint_jwt(
            secret=server.secret,
            email=email,
            issuer=server.issuer,
            audience=server.audience,
            ttl=server.ttl_seconds,
            now=now,
        )
        headers = {**(server.config.get("headers") or {}), "Authorization": f"Bearer {token}"}
        out[name] = {**server.config, "headers": headers}
    return out


def refresh_seconds(delegated: dict[str, DelegatedServer]) -> float | None:
    """How long a session may keep a client opened with these tokens.

    Half the shortest TTL: a turn can park on a human approval for a long time, so
    a token minted at connect must still be valid well after the turn starts."""
    if not delegated:
        return None
    return min(s.ttl_seconds for s in delegated.values()) / 2
