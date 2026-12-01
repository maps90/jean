from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# A remote MCP server that must know WHO jean is serving this turn.
#
# Every other remote server gets headers fixed at boot. A gateway that acts on behalf
# of people needs the person instead: put a placeholder in a header value and jean
# fills it in per turn, from the Slack event (never from anything the model reads).
#
#     "gateway": {
#       "type": "http",
#       "url": "https://gateway.internal.example/mcp",
#       "headers": {
#         "Authorization": "Bearer ${GATEWAY_CLIENT_TOKEN}",
#         "X-Gateway-Slack-User": "{{slack.user_id}}",
#         "X-Gateway-Slack-Email": "{{slack.user_email}}"
#       }
#     }
#
# `${VAR}` is still expanded once at boot; `{{...}}` per turn. jean decides nothing
# about what the person may do -- the server does, from who they are.
#
# Fail closed: a turn with no author (a schedule with no creator, a bot) gets no such
# server at all, never the server as somebody else.
USER_ID = "{{slack.user_id}}"
USER_EMAIL = "{{slack.user_email}}"
_PLACEHOLDERS = (USER_ID, USER_EMAIL)


@dataclass(frozen=True)
class Requester:
    """The Slack user a turn serves. Equality decides whether a cached client, whose
    headers were fixed at connect, still speaks for the right person."""

    slack_user_id: str
    email: str | None


def _uses_requester(cfg: dict[str, Any]) -> bool:
    return any(
        isinstance(v, str) and any(p in v for p in _PLACEHOLDERS)
        for v in (cfg.get("headers") or {}).values()
    )


def split_per_requester(
    remote: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """(servers with fixed headers, servers whose headers name the requester)."""
    static = {n: c for n, c in remote.items() if not _uses_requester(c)}
    per = {n: c for n, c in remote.items() if _uses_requester(c)}
    return static, per


def servers_for(
    requester: Requester | None, per_requester: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """The per-requester servers with this turn's person filled in; none without one."""
    if requester is None:
        return {}
    values = {USER_ID: requester.slack_user_id, USER_EMAIL: requester.email or ""}

    def fill(v: Any) -> Any:
        if not isinstance(v, str):
            return v
        for k, val in values.items():
            v = v.replace(k, val)
        return v

    return {
        name: {**cfg, "headers": {k: fill(v) for k, v in (cfg.get("headers") or {}).items()}}
        for name, cfg in per_requester.items()
    }
