"""Every turn ends in one answer form, and jean posts exactly that, once."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from jean.db.memory import MemoryStore
from jean.session.answer import ANSWER_FORMAT, Answer, read_answer
from jean.session.session import MUTE_TURN_NOTICE, JeanSession
from jean.session.transcript import LocalTranscripts


@dataclass
class TextBlock:
    text: str


@dataclass
class ToolUseBlock:
    name: str
    input: dict = field(default_factory=dict)


@dataclass
class AssistantMessage:
    content: list


@dataclass
class ResultMessage:
    structured_output: Any = None
    session_id: str = "s1"


class FakeChat:
    def __init__(self):
        self.posts: list[str] = []

    async def set_status(self, *_a):
        pass

    async def reply(self, channel, thread_ts, text):
        self.posts.append(text)
        return "1.0"


async def _turn(
    tmp_path: Path, stream: list, *, trigger: str = "human", refused: tuple[str, ...] = ()
) -> list[str]:
    pending = [[], list(refused)]  # nothing before the turn, these during it

    class Client:
        def __init__(self, *, options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def query(self, text):
            pass

        async def receive_response(self):
            for message in stream:
                yield message

    store, chat = MemoryStore(), FakeChat()
    await JeanSession(
        "C1",
        "111.0",
        store=store,
        chat=chat,
        options_factory=lambda resume, mode=None: {},
        client_factory=Client,
        transcripts=store,
        local=LocalTranscripts(cli_home=tmp_path, cwd=Path("/w")),
        max_transcript_bytes=1024,
        settle_timeout=0.01,
        settle_interval=0.001,
        settle_quiet=0.001,
        slow_turn_seconds=0.0,
        take_refused=lambda: pending.pop(0) if pending else [],
    ).run_turn("go", trigger=trigger)
    return chat.posts


def _form(status: str, **fields: Any) -> dict:
    return {"answer": {"status": status, **fields}}


@pytest.mark.parametrize(
    ("form", "posted"),
    [
        (_form("done", message="Root cause: disk full."), "Root cause: disk full."),
        (
            _form("question", message="Found two.", questions=["Which one?"]),
            "Found two.\n\nWhich one?",
        ),
        (_form("question", message="", questions=["A?", "B?"]), "1. A?\n2. B?"),
    ],
)
def test_the_form_is_what_gets_posted(form, posted):
    answer = read_answer(form)
    assert answer is not None
    assert answer.text == posted


@pytest.mark.parametrize("form", [None, {}, {"answer": "hi"}, _form("done", message="  ")])
def test_a_form_that_says_nothing_is_not_an_answer(form):
    assert read_answer(form) is None


def test_silence_is_explicit_and_old_schedules_still_get_it():
    assert read_answer(_form("silent")) == Answer("silent", "")
    assert read_answer(_form("done", message="NO_REPLY")) == Answer("silent", "")


def test_a_question_needs_questions_to_fit_the_form():
    """This is what makes "Questions before I start:" with nothing after it impossible."""
    kinds = ANSWER_FORMAT["schema"]["properties"]["answer"]["anyOf"]
    question = next(k for k in kinds if k["properties"]["status"]["const"] == "question")
    assert "questions" in question["required"]
    assert question["properties"]["questions"]["minItems"] == 1


async def test_notes_and_narration_never_replace_or_repeat_the_answer(tmp_path):
    stream = [
        AssistantMessage([ToolUseBlock("mcp__jean_slack__progress")]),
        AssistantMessage([TextBlock("let me look"), ToolUseBlock("Bash")]),
        AssistantMessage([TextBlock("a draft"), ToolUseBlock("StructuredOutput")]),
        ResultMessage(_form("done", message="The findings.")),
    ]
    assert await _turn(tmp_path, stream) == ["The findings."]


async def test_a_turn_cut_short_posts_what_there_is_rather_than_nothing(tmp_path):
    cut_short = [AssistantMessage([TextBlock("Disk is at 87%.")]), ResultMessage()]
    assert await _turn(tmp_path, cut_short) == ["Disk is at 87%."]
    nothing = [AssistantMessage([ToolUseBlock("Bash")]), ResultMessage()]
    assert await _turn(tmp_path, nothing) == [MUTE_TURN_NOTICE]


async def test_only_a_schedule_may_stay_silent(tmp_path):
    stream = [AssistantMessage([ToolUseBlock("StructuredOutput")]), ResultMessage(_form("silent"))]
    assert await _turn(tmp_path, stream, trigger="schedule") == []
    assert await _turn(tmp_path, stream) == [MUTE_TURN_NOTICE]


async def test_the_thread_is_told_what_was_not_approved(tmp_path):
    """The agent may finish another way. Without this line it looks as if the action on the
    expired card ran anyway."""
    stream = [ResultMessage(_form("done", message="PR opened."))]
    stream.insert(0, AssistantMessage([ToolUseBlock("StructuredOutput")]))
    [posted] = await _turn(tmp_path, stream, refused=("Not run: clone (nobody answered in time)",))
    assert posted == "PR opened.\n\n_Not run: clone (nobody answered in time)_"
