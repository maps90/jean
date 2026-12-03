from __future__ import annotations

from jean.slack.message_text import message_text


def test_an_alert_posted_as_an_attachment_is_readable():
    raw = {
        "bot_id": "B1",
        "text": "",
        "attachments": [
            {
                "fallback": "unused",
                "title": "[FIRING] HighCPU",
                "text": "node-1 is hot",
                "fields": [{"title": "severity", "value": "critical"}],
            },
            {"fallback": "only a fallback"},
        ],
    }
    assert message_text(raw) == (
        "[FIRING] HighCPU\nnode-1 is hot\nseverity: critical\nonly a fallback"
    )


def test_a_bots_blocks_win_over_its_shortened_text():
    raw = {
        "bot_id": "B1",
        "text": "Root cause...",
        "blocks": [
            {"type": "markdown", "text": "Root cause: the disk filled up."},
            {"type": "section", "text": {"type": "mrkdwn", "text": "see *db-1*"}},
            {"type": "actions", "elements": [{"type": "button", "text": {"text": "Silence"}}]},
        ],
    }
    assert message_text(raw) == "Root cause: the disk filled up.\nsee *db-1*"


def test_a_persons_text_is_not_repeated_from_their_rich_text():
    rich = [
        {
            "type": "rich_text",
            "elements": [
                {
                    "type": "rich_text_section",
                    "elements": [
                        {"type": "text", "text": "ask "},
                        {"type": "user", "user_id": "U1"},
                    ],
                }
            ],
        }
    ]
    assert message_text({"user": "U2", "text": "ask <@U1>", "blocks": rich}) == "ask <@U1>"
    assert message_text({"user": "U2", "text": "", "blocks": rich}) == "ask <@U1>"
