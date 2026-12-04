"""How a turn ends: the agent states its answer, and jean posts exactly that.

There used to be two ways to answer (a Slack tool, or the last thing the model wrote) and
code that guessed which one counted. Every guess had a case where the answer was lost or
posted twice. Now the model must fill in this form to end a turn, and an answer that
promises questions without containing any does not fit the form.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# What scheduled prompts written before this format say to post nothing.
_LEGACY_SILENCE = "NO_REPLY"

_MESSAGE = (
    "The whole reply in markdown, as people will read it. Nothing else you write in the "
    "turn is shown to them, so include every finding, link and number they need."
)


def _kind(status: str, when: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "description": when,
        "properties": {"status": {"type": "string", "const": status}, **fields},
        "required": ["status", *fields],
        "additionalProperties": False,
    }


ANSWER_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "answer": {
                "anyOf": [
                    _kind(
                        "done",
                        "The request is answered or carried out. The usual case.",
                        message={"type": "string", "minLength": 1, "description": _MESSAGE},
                    ),
                    _kind(
                        "question",
                        "You cannot go on without something only a person can tell you. Not for "
                        "anything you could look up, and not to ask for approval "
                        "(request_approval does that).",
                        message={
                            "type": "string",
                            "description": "What you found so far, in markdown, without the "
                            "questions. Empty if there is nothing to say first.",
                        },
                        questions={
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "string", "minLength": 1},
                            "description": "Each question in full. They are posted as a list "
                            "under the message.",
                        },
                    ),
                    _kind(
                        "silent",
                        "Post nothing. Only for a scheduled job that was told to stay quiet "
                        "when there is nothing to report.",
                    ),
                ]
            }
        },
        "required": ["answer"],
        "additionalProperties": False,
    },
}


@dataclass(frozen=True)
class Answer:
    status: str  # "done" | "question" | "silent"
    text: str  # what to post; "" only when silent


def read_answer(structured: Any) -> Answer | None:
    """The turn's answer, or None if the form is missing or says nothing.

    The CLI has already checked it against the schema. This re-checks only what posting
    depends on, because the alternative to a None here is an empty Slack message.
    """
    form = structured.get("answer") if isinstance(structured, dict) else None
    if not isinstance(form, dict):
        return None
    status, message = form.get("status"), str(form.get("message") or "").strip()
    if status == "silent" or message == _LEGACY_SILENCE:
        return Answer("silent", "")
    questions = [q.strip() for q in form.get("questions") or [] if str(q).strip()]
    if len(questions) == 1:
        message = f"{message}\n\n{questions[0]}"
    elif questions:
        listed = "\n".join(f"{n}. {q}" for n, q in enumerate(questions, 1))
        message = f"{message}\n\n{listed}"
    message = message.strip()
    return Answer(str(status), message) if message else None
