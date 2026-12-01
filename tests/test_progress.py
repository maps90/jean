from __future__ import annotations

from jean.session.progress import describe, status_line


def test_describe_names_the_step_without_its_arguments():
    cmd = "PGPASSWORD=s3cret psql -h 10.0.0.5 -c 'select * from patients'"
    assert describe("Bash", {"command": cmd}) == "running psql"
    assert (
        describe("Bash", {"command": "/app/.venv/bin/python3 /tmp/chart.py"}) == "running python3"
    )
    assert describe("mcp__portico__gsheets__update_values", {}) == "Google Sheets: update values"
    assert (
        describe("mcp__plugin_grafana_grafana__query_prometheus", {}) == "Grafana: query prometheus"
    )
    assert describe("mcp__jean_kb__kb_write", {}) == "the knowledge base: kb write"
    assert (
        describe("Skill", {"skill": "frontend-design:frontend-design"})
        == "using the frontend-design skill"
    )
    assert (
        describe("WebFetch", {"url": "https://internal.example/x?token=abc"})
        == "reading a web page"
    )


def test_status_line_is_bounded():
    line = status_line(3, "x" * 500)
    assert line.startswith("is working · step 3: ")
    assert len(line) <= 90
