from __future__ import annotations

import pytest

from jean.gateway.commands import Command, parse_command


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<@UBOT> /stop", Command("stop")),
        ("<@UBOT|anya>   /STOP  ", Command("stop")),
        ("/stop", Command("stop")),  # a DM: no mention
        ("<@UBOT> /1-on-1", Command("1-on-1")),
        ("<@UBOT> /1on1 off", Command("1-on-1", "off")),
        ("<@UBOT> /mode plan", Command("mode", "plan")),
        ("<@UBOT> /var/log is full", None),  # a path, not a command
        ("<@UBOT> please /stop the deploy", None),  # not at the start
        ("<@UBOT> what does /help do?", None),
    ],
)
def test_parse_command(text, expected):
    assert parse_command(text, "UBOT") == expected
