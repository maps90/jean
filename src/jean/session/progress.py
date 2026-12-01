from __future__ import annotations

import re
from typing import Any

# The status line Slack shows under the thread ("<Agent> is working · ...") is
# visible to everyone in the channel, so it names WHAT kind of step is running,
# never its arguments: a shell command, a query or a URL can carry a secret, an
# internal host or patient data. A program name or a tool name cannot.
_MAX = 90

_BUILTIN = {
    "Read": "reading files",
    "Grep": "searching files",
    "Glob": "listing files",
    "Write": "writing a file",
    "Edit": "editing a file",
    "MultiEdit": "editing a file",
    "NotebookEdit": "editing a notebook",
    "WebFetch": "reading a web page",
    "WebSearch": "searching the web",
    "ToolSearch": "loading tools",
    "TodoWrite": "planning the steps",
    "Task": "delegating a sub-task",
    "Agent": "delegating a sub-task",
}

# Friendly names for the MCP services an agent commonly talks to. Anything else
# falls back to the server/provider segment of the tool id.
_SERVICES = {
    "gdrive": "Google Drive",
    "gdocs": "Google Docs",
    "gsheets": "Google Sheets",
    "gslides": "Google Slides",
    "gcal": "Google Calendar",
    "jira": "Jira",
    "github": "GitHub",
    "slack": "Slack",
    "jean_slack": "Slack",
    "jean_kb": "the knowledge base",
    "jean_schedule": "schedules",
    "grafana": "Grafana",
    "elasticsearch": "Elasticsearch",
    "kubernetes": "Kubernetes",
    "kubectl": "Kubernetes",
    "argocd": "ArgoCD",
    "portico": "the gateway",
}
_PROGRAM = re.compile(r"^\s*(?:\w+=\S+\s+)*(?:sudo\s+)?([\w./-]+)")


def _service(server: str, rest: list[str]) -> tuple[str, str]:
    """(service label, tool name) from an mcp__<server>__<...>__<tool> id."""
    tool = rest[-1] if rest else ""
    # A gateway namespaces its providers: mcp__<gateway>__<provider>__<tool>.
    if len(rest) >= 2:
        provider = rest[-2]
        return _SERVICES.get(provider, provider), tool
    key = next((k for k in _SERVICES if server == k or server.endswith("_" + k)), None)
    return (_SERVICES[key] if key else server.removeprefix("plugin_")), tool


def describe(tool_name: str, tool_input: dict[str, Any] | None) -> str:
    """A short, argument-free phrase for one tool call."""
    if tool_name == "Bash":
        command = str((tool_input or {}).get("command", ""))
        m = _PROGRAM.match(command)
        program = m.group(1).rsplit("/", 1)[-1] if m else ""
        return f"running {program}" if program else "running a command"
    if tool_name == "Skill":
        skill = str((tool_input or {}).get("skill", "")).split(":")[-1]
        return f"using the {skill} skill" if skill else "using a skill"
    if tool_name in _BUILTIN:
        return _BUILTIN[tool_name]
    if tool_name.startswith("mcp__"):
        _, server, *rest = tool_name.split("__")
        label, tool = _service(server, rest)
        action = tool.replace("_", " ").strip()
        return f"{label}: {action}" if action else f"using {label}"
    return f"using {tool_name}"


def status_line(step: int, description: str) -> str:
    text = f"is working · step {step}: {description}"
    return text if len(text) <= _MAX else text[: _MAX - 1] + "…"
