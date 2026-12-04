"""Evals run a real model with the developer's login. This is what keeps it off their machine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from evals.harness import Run, _isolate, is_allowed


@pytest.mark.parametrize(
    ("name", "tool_input", "allowed"),
    [
        ("mcp__cluster__pod_logs", {}, True),
        ("StructuredOutput", {}, True),
        ("Write", {"file_path": "report.csv"}, True),
        ("Write", {"file_path": "{home}/workspaces/report.csv"}, True),
        ("Write", {"file_path": "../../outside.txt"}, False),
        ("Read", {"file_path": "/etc/hosts"}, False),
        ("Read", {"file_path": "{home}/link/secret"}, False),
        ("Bash", {"command": "ls"}, False),
        ("Glob", {"pattern": "/**"}, False),
        ("Agent", {}, False),
        ("mcp__claude_ai_Slack__slack_send_message", {}, False),
        ("mcp__cluster", {}, False),
        ("SomethingNew", {}, False),
    ],
)
def test_only_the_scenarios_own_tools_and_folder(tmp_path, name, tool_input, allowed):
    home = (tmp_path / "run").resolve()
    (home / "workspaces").mkdir(parents=True)
    (tmp_path / "secret").write_text("x")
    (home / "link").symlink_to(tmp_path)
    filled = {k: v.replace("{home}", str(home)) for k, v in tool_input.items()}
    assert is_allowed(name, filled, servers=frozenset({"cluster"}), home=home) is allowed


async def test_the_guard_is_attached_and_denies(tmp_path):
    run = Run()
    options = _isolate(
        ClaudeAgentOptions(mcp_servers={"cluster": SimpleNamespace()}), run, tmp_path
    )
    [matcher] = options.hooks["PreToolUse"]
    assert matcher.matcher is None  # every tool
    verdict = await matcher.hooks[0](
        {"tool_name": "Bash", "tool_input": {"command": "ls"}}, None, None
    )
    assert verdict["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert run.blocked == ["Bash"]
    assert options.strict_mcp_config is True
