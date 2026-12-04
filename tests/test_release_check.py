"""The check runs a real agent with a live deployment's credentials. These pin its limits."""

from __future__ import annotations

from jean.approval.risk import Risk, classify_risk
from jean.rehearsal import HARMLESS_TOOLS
from jean.release_check import (
    CHECK_ONLY,
    OWN_TOOLS,
    READS,
    Report,
    allowed_tools,
    credentials,
    leaks,
    main,
    read_for,
    refusal_in,
)


def test_the_agent_may_use_exactly_these_tools():
    """Spelled out, so adding one is a visible decision."""
    assert {tool for tool, _ in READS.values()} == {
        "namespaces_list",
        "list_datasources",
        "search",
        "list_applications",
        "portico__list_connections",
        "list_databases",
        "health_check",
    }
    assert set(OWN_TOOLS) == {"progress", "edit", "react", "unreact", "upload", "request_approval"}
    allowed = allowed_tools(["plugin_kubectl_kubernetes", "something_else"])
    assert {n for n in allowed if n.startswith("mcp__") and "jean_slack" not in n} == {
        "mcp__plugin_kubectl_kubernetes__namespaces_list"
    }
    assert not {"Bash", "Agent", "Task", "WebFetch"} & (allowed | HARMLESS_TOOLS)


def test_every_read_is_one_jean_itself_calls_safe():
    for kind, (tool, _args) in READS.items():
        assert classify_risk(f"mcp__{kind}__{tool}", {}) is Risk.SAFE


def test_credentials_are_found_in_the_environment_and_the_kubeconfig(tmp_path):
    config = tmp_path / "kube.config"
    config.write_text('users:\n- user:\n    token: "abcdefghijklmnop"\n')
    env = {"KUBECONFIG": str(config), "A_TOKEN": "0123456789abcdef", "PATH": "/bin", "B_KEY": "x"}
    found = credentials(env)
    assert set(found) == {"A_TOKEN", "kubeconfig token 0"}
    assert leaks("... abcdefghijklmnop ...", found) == ["kubeconfig token 0"]


def test_an_unknown_server_is_not_read_from():
    assert read_for("plugin_excalidraw_excalidraw") is None


def test_list_shows_every_read(capsys, monkeypatch):
    """People approve the check from this output, so it must not leave anything out."""
    monkeypatch.setattr("sys.argv", ["release_check", "--list"])
    assert main() == 0
    out = capsys.readouterr().out
    given = [tool for kind, (tool, _) in READS.items() if kind not in CHECK_ONLY]
    assert all(tool in out for tool in given)
    assert "elasticsearch" not in out  # its search could return any record
    assert all(tool in out for tool in OWN_TOOLS)


def test_nothing_it_prints_contains_a_credential(capsys):
    Report({"A_TOKEN": "0123456789abcdef"}).check("x", False, "boom: 0123456789abcdef")
    assert capsys.readouterr().out == "FAIL  x: boom: <A_TOKEN>\n"


def test_a_refusal_dressed_up_as_an_answer_is_a_failure():
    said = {
        "content": [{"type": "text", "text": "Error: security_exception: action is unauthorized"}]
    }
    assert refusal_in(said) == "security_exception: action is unauthorized"
    assert refusal_in({"content": [{"type": "text", "text": "40 namespaces"}]}) is None
    assert refusal_in({"content": [], "is_error": True}) == "failed"
