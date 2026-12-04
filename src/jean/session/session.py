from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from jean.metrics.null import NullMetrics
from jean.ports import (
    AnsweredTurnError,
    ChatSurface,
    MetricsSink,
    SessionRow,
    SessionStore,
    TranscriptStore,
)
from jean.session.progress import describe, status_line
from jean.session.transcript import LocalTranscripts

logger = logging.getLogger(__name__)

# session/ is domain code and must not import claude_agent_sdk (CLAUDE.md's layering
# rule), so run_turn matches the SDK's AssistantMessage structurally, by class name,
# rather than importing the real class and using isinstance. This string is the whole
# of that contract: if claude_agent_sdk ever renames the class, matching against a
# hardcoded literal would silently stop counting -- collapsing the settle target to
# baseline+0 and returning before the CLI finishes writing the turn (the exact
# data-loss bug this module exists to prevent). tests/test_session.py pins this
# constant against the real SDK class's `__name__`, so a rename fails that test
# loudly instead. `_settle`'s `count_reliable` flag is the runtime backstop for the
# same failure: if a turn streams zero matches despite otherwise succeeding, it falls
# back to a conservative quiet-only wait instead of trusting target == baseline.
ASSISTANT_MESSAGE_CLASS_NAME = "AssistantMessage"

# Two more SDK messages matched by name, for the same layering reason and with the
# same soft-dependency risk -- tests/test_session_metrics.py pins both.
#
# ResultMessage ends every turn and carries what the turn cost (`usage`,
# `total_cost_usd`) plus how it failed (`is_error`, `api_error_status`).
# RateLimitEvent is emitted only when the CLI's rate-limit state changes, which on a
# subscription token is the earliest warning that the window is about to run out.
#
# A rename here is less dangerous than the AssistantMessage one -- it costs
# observability, not data -- so there is no runtime backstop, only the pinning test.
RESULT_MESSAGE_CLASS_NAME = "ResultMessage"
RATE_LIMIT_EVENT_CLASS_NAME = "RateLimitEvent"

# HTTP statuses that mean "slow down", not "you sent something wrong". Only these
# get the `rate_limited` outcome: filing a 400 under throttling would send an
# operator looking for capacity they already have.
RATE_LIMIT_STATUSES = frozenset({429, 529})

# The `jean_slack` tools by which the agent CHOOSES to say its answer. A turn whose
# last real step was one of them has already spoken, so `_deliver` stays out of the
# way and the final message is not sent as well. Work done AFTER speaking means what
# was said was an ack or a plan, not the answer -- see `_spoke_after`.
#
# react/unreact are deliberately absent: an emoji acknowledges, it never answers.
#
# request_approval is absent for a subtler reason. It does post a Block Kit card, and
# it was once listed here on that basis -- but the card is a QUESTION asked mid-turn,
# and the approved work necessarily happens after it, in the same turn. Because
# `spoke` latches for the rest of the turn, listing it suppressed the message that
# said what the approved work actually did: reported in production as an agent that
# filed a set of Jira tickets after an explicit approval and then never mentioned
# them, leaving the approver to go and look. A question is not an answer.
SPEAKING_TOOLS = frozenset(
    {
        "mcp__jean_slack__reply",
        "mcp__jean_slack__edit",
        "mcp__jean_slack__upload",
    }
)

# Calls that tidy up after an answer rather than work towards one, so they do not
# reopen a turn that has spoken: reply, then react or save a KB page, then "Done."
# must not post the "Done." as well.
HOUSEKEEPING_TOOLS = frozenset(
    {
        "mcp__jean_slack__react",
        "mcp__jean_slack__unreact",
        "mcp__jean_kb__kb_write",
    }
)

# Posted mid-turn when a turn outruns `slow_turn_seconds`. Deliberately vague about
# what is happening: jean cannot see inside the model's reasoning, and inventing a
# progress claim it cannot substantiate would be worse than saying nothing precise.
# A final reply that is exactly this posts nothing. For scheduled jobs whose
# output lives elsewhere (a KB digest writes Docs); people never see the word.
SILENT_REPLY = "NO_REPLY"

# Sent once when a turn's final message stops where a list should start. Models do end
# a turn on "Questions before I start:" with nothing after it, and the thread then waits
# on questions nobody was asked. It asks for the whole message because none of it has
# been posted yet.
UNFINISHED_NUDGE = (
    "[automatic check, not from a person] Your last message ended at a colon, so whatever "
    "was meant to follow it is missing. It has not been posted. Write the whole message "
    "again with that part included. If the missing part was a question you can answer by "
    "reading or checking something, do that now instead of asking."
)
_EMOJI_AT_END = re.compile(r":[a-z0-9_+'-]+:$", re.IGNORECASE)

SLOW_TURN_NOTICE = "_on it \u2014 this one's taking a while, still working._"

# Said instead of SLOW_TURN_NOTICE when the turn is parked on the approval gate.
# The distinction is whose move it is: a slow turn is jean's, an approval wait is
# the human's. Saying "still working" while blocked on a decision was actively
# wrong -- reported in production as "i havent approve anything yet" -- and an
# approval can sit for the full approval_ttl (30 min), so every long-parked turn
# would have claimed progress it was not making.
APPROVAL_WAIT_NOTICE = "_waiting on an approval above \u2014 nothing moves until it's decided._"

# Said when a turn ends having neither spoken nor produced any text to deliver.
# Silence is the one outcome that must never reach the thread: it is indistinguishable
# from jean being broken, which sends people debugging the gateway, the database and
# Slack for something the model simply declined to say.
MUTE_TURN_NOTICE = (
    "I finished working on that but produced no reply -- nothing to show for it. "
    "Worth asking again, and worth a look at my logs if it keeps happening."
)


# Extensions the document skills actually produce. Deliberately narrow: an
# investigation names paths constantly (`/etc/hosts`, `values.yaml`, a .jsonl), and a
# broad match would append a spurious footnote to almost every answer.
_DELIVERABLE_SUFFIXES = (".docx", ".xlsx", ".pptx", ".pdf", ".csv")
_FILENAME_RE = re.compile(
    r"[\w.\-]+(?:" + "|".join(re.escape(x) for x in _DELIVERABLE_SUFFIXES) + r")\b"
)


def _named_document(text: str) -> str | None:
    """The first deliverable-looking filename in `text`, if any.

    Used only to warn that a file was described but never uploaded -- automatic
    delivery carries text, never an attachment. Matching is on the extension, not
    on phrasing, because "here is X", "attached", "I built X" and silence-then-a-
    filename are all the same mistake.
    """
    m = _FILENAME_RE.search(text)
    return m.group(0) if m else None


def _blocks_of(msg: object) -> list:
    """An AssistantMessage's content blocks, defensively.

    Duck-typed for the same reason the class match is (CLAUDE.md's layering rule
    keeps the SDK out of session/), and tolerant because this runs on the path that
    delivers a human their answer: a shape jean does not recognise must degrade to
    "found no text" rather than raise and lose the turn.
    """
    content = getattr(msg, "content", None)
    return content if isinstance(content, list) else []


def _tool_calls(msg: object) -> list[tuple[str, dict]]:
    """(name, input) for each tool_use block in an AssistantMessage, duck-typed."""
    calls = []
    for b in _blocks_of(msg):
        name = getattr(b, "name", None)
        if isinstance(name, str):
            raw = getattr(b, "input", None)
            calls.append((name, raw if isinstance(raw, dict) else {}))
    return calls


def _called_a_speaking_tool(msg: object) -> bool:
    return any(getattr(b, "name", None) in SPEAKING_TOOLS for b in _blocks_of(msg))


def _spoke_after(spoke: bool, msg: object) -> bool:
    """Whether the agent's answer is already in the thread once `msg` has run.

    Not a latch. An agent that replies "on it", investigates, and ends on its findings
    has not answered with the "on it": latching there dropped the findings, and the
    agent went on to refer to a message nobody could see.
    """
    if _called_a_speaking_tool(msg):
        return True
    worked = any(name not in HOUSEKEEPING_TOOLS for name, _ in _tool_calls(msg))
    return spoke and not worked


def _text_of(msg: object) -> str | None:
    """The message's text blocks joined, or None if it carried no usable text.

    Whitespace-only is None: a blank final message is not an answer, and posting it
    would look exactly like the silence it is meant to replace.
    """
    parts = [
        t.strip()
        for b in _blocks_of(msg)
        if isinstance(t := getattr(b, "text", None), str) and t.strip()
    ]
    return "\n\n".join(parts) or None


def _is_unfinished(text: str | None) -> bool:
    """Whether a final message promises something after it that is not there."""
    ending = (text or "").rstrip().rstrip("*_ ")
    return ending.endswith(":") and not _EMOJI_AT_END.search(ending)


class JeanSession:
    """One Slack thread's persistent claude-agent session.

    A client connects lazily on the first `run_turn` and is kept open across
    subsequent turns on *this* instance for efficiency; correctness never
    depends on that, though -- `sdk_session_id` is persisted to the
    SessionStore after every turn, so if this instance (or its cached client)
    is ever dropped, the next `run_turn` (here or on another worker) resumes
    from the stored id (the stateless-worker model).

    The CLI keeps a thread's transcript on the *local* disk of whichever pod
    wrote it, though, so a cached client is not enough: this class also
    hydrates that transcript from the TranscriptStore before a cold connect,
    and archives it back after every turn, so any worker can pick the thread
    up. A `turn_seq` counter on the session row guards a cached client against
    silently going stale when another worker took a turn in between (see
    `run_turn`).
    """

    def __init__(
        self,
        channel: str,
        thread_ts: str,
        *,
        store: SessionStore,
        chat: ChatSurface,
        options_factory: Callable[[str | None, str | None], Any],
        client_factory: Callable[..., Any],
        transcripts: TranscriptStore,
        local: LocalTranscripts,
        max_transcript_bytes: int,  # no default: Settings.transcript_max_mb owns the number
        # The settle wait (see _settle). Defaults kept only so a test can build a
        # JeanSession without caring; production wires all three from Settings.
        settle_timeout: float = 10.0,
        settle_interval: float = 0.1,
        settle_quiet: float = 1.0,
        # Post a heads-up if the turn is still running after this many seconds.
        # 0 disables. Not unconditional on purpose: an "on it" on every quick
        # lookup is noise, and the persona instruction says as much -- what needs
        # acknowledging is the turn that runs long enough to look broken.
        slow_turn_seconds: float = 20.0,
        kb_hint: Callable[[str], Awaitable[str | None]] | None = None,
        # Reports whether this thread has an approval outstanding. Injected rather
        # than reached for: session/ must not import the gate (CLAUDE.md layering),
        # and a default of "nothing pending" keeps single-process and test wiring
        # working without claiming an approval that does not exist.
        approval_pending: Callable[[], bool] | None = None,
        # Where per-turn cost and health counters go. Defaults to the no-op sink so
        # tests and single-process runs wire nothing; server.py injects the real one.
        metrics: MetricsSink | None = None,
    ) -> None:
        self._channel = channel
        self._thread_ts = thread_ts
        self._store = store
        self._chat = chat
        self._kb_hint = kb_hint
        self._options_factory = options_factory
        self._client_factory = client_factory
        self._transcripts = transcripts
        self._local = local
        self._max_transcript_bytes = max_transcript_bytes
        self._settle_timeout = settle_timeout
        self._settle_interval = settle_interval
        self._settle_quiet = settle_quiet
        self._slow_turn_seconds = slow_turn_seconds
        self._approval_pending = approval_pending or (lambda: False)
        self._metrics = metrics or NullMetrics()
        self._client: Any | None = None
        # The permission mode the cached client was opened with; the SDK fixes
        # it at connect, so a later /mode only lands on a fresh client.
        self._mode: str | None = None
        self._seen_seq: int = 0  # turn_seq this instance's client is current with
        self._sid: str | None = None  # session id its transcript is stored under
        self._live_sid: str | None = None  # id of the .jsonl the OPEN client writes to
        self._archived = False  # is the store's copy up to date with local disk?
        self._busy = False  # is a turn in flight? (the idle sweeper must not close us)
        # Per-turn counters, reset at the top of each run_turn and read by its
        # completion log. Initialized here so they exist before the first turn.
        self._rounds = 0
        self._tools = 0
        self._spoke = False

    @property
    def busy(self) -> bool:
        """True while a turn is in flight. The idle sweeper reads this: closing a
        session mid-turn tears down the client and deletes the .jsonl the CLI child
        still has open, so the turn would archive nothing and the thread would
        rewind. A turn parked on a human approval outlives the idle window
        (approval_ttl 30min > idle_minutes 15), so "idle" is not "not running"."""
        return self._busy

    async def _open(self, resume: str | None, permission_mode: str | None) -> Any:
        options = self._options_factory(resume, permission_mode)
        client = self._client_factory(options=options)
        try:
            await client.__aenter__()
        except BaseException:
            with contextlib.suppress(Exception):
                await client.__aexit__(None, None, None)
            raise
        self._mode = permission_mode
        return client

    async def _connect(self, row: SessionRow | None) -> Any:
        """Connect a client, resuming the stored sdk_session_id when there is one.

        The stored id can outlive the transcript it names: the CLI writes each
        conversation to the *local* filesystem ($HOME/.claude/projects/<cwd>/
        <id>.jsonl) while jean persists only the id in Postgres, so a restarted
        pod -- or any other replica -- resumes an id it cannot see and the CLI
        exits 1 during startup, before the turn even begins. This worker may
        simply never have handled this thread before, though, so before
        attempting the resume we materialize Postgres's copy of the transcript
        onto our own disk -- that is the common case under N>1 workers, and it
        is what makes the resume succeed instead of silently starting fresh.

        Only if the transcript is genuinely gone (e.g. expired by retention,
        or this is the very first turn) does the resume fail. Rather than fail
        the user's message, reconnect without `resume`: the thread keeps
        working, having lost the agent's memory of its earlier turns (the next
        ResultMessage overwrites the unusable id in the store).

        A startup failure that is *not* about the resume id (bad --plugin-dir,
        bad auth) exits 1 the same way, so tell them apart by outcome rather
        than by parsing the CLI's stderr: if connecting without `resume` fails
        too, it was never the resume -- propagate, and leave the stored id
        alone.

        `row` is read once by run_turn and passed in (rather than re-fetched
        here) so the two things a connect depends on -- the id/transcript to
        resume and the thread's permission_mode, which the SDK bakes in at
        connect and cannot change later -- come from the SAME snapshot as the
        staleness checks that decided to call us.
        """
        committed_seq = self._seen_seq  # the turn_seq THIS instance last committed
        resume = row.sdk_session_id if row else None
        mode = row.permission_mode if row else None
        self._seen_seq = row.turn_seq if row else 0
        if resume is None:
            self._live_sid = None  # a fresh session writes a .jsonl we cannot name yet
            self._needs_history = True
            client = await self._open(None, mode)
            # Counted only once the open SUCCEEDED: a failed connect started no
            # conversation, and counting the attempt would inflate the new-session
            # rate exactly during an auth outage, when it is least true.
            self._metrics.session_started()
            return client

        # ... unless OUR local file is the newer copy. `_archived is False` for
        # `_sid` means the store never took our last turn (a save() failed, or the
        # transcript was over the cap), so its blob is older and hydrating from it
        # would erase that turn. Only this instance's own bookkeeping can tell us
        # that, and it is trustworthy here: the staleness path in run_turn calls
        # close() before reconnecting, and close() deletes the local file whenever
        # it IS archived -- so a file that survives with `_archived False` is
        # genuinely ours.
        #
        # Ours, but only *newer* while we are still the thread's most recent
        # writer -- hence `turn_seq == committed_seq`. If the row has advanced past
        # the seq we committed, another worker took a turn in between: it hydrated
        # the store's copy (which lacks our un-archived turn), answered on top of
        # it, and archived. Our file is then not ahead of the store, just a
        # divergent branch, and resuming it would archive a history missing THEIR
        # turn over theirs -- destroying an answer the user has already seen. The
        # store's turn_seq is the authority: once it moves past us it is canonical,
        # so we hydrate and swallow the loss of our own un-archived turn. Converging
        # on the store costs one turn; the alternative is a lost update that can
        # ping-pong between workers forever.
        local_is_newer = (
            self._sid == resume
            and not self._archived
            and self._seen_seq == committed_seq
            and self._local.path(resume).exists()
        )
        if not local_is_newer:
            data = await self._transcripts.load(self._channel, self._thread_ts, resume)
            if data is not None:
                self._local.write(resume, data)
        try:
            client = await self._open(resume, mode)
        except Exception:
            client = await self._open(None, mode)
            # Only now do we know the resume id itself was refused: a failure that
            # was never about the resume (bad auth, bad --plugin-dir) would have
            # failed here too and propagated, leaving the file untouched. So the
            # file for THAT id is dead weight -- this turn gets a new session id
            # and nothing will ever reference the old one again. Delete it whether
            # we hydrated it from the store or it was our own un-archived copy;
            # the CLI has told us that copy cannot be resumed, and leaving it
            # orphans it on this pod's disk forever.
            self._local.delete(resume)
            self._live_sid = None  # a fresh session: a new .jsonl under a new id
            # Only NOW is this known to be memory loss. The bare `_open` above
            # succeeded, so the failure really was about the resume id -- had it
            # been bad auth or a bad --plugin-dir, that call would have raised too
            # and propagated, and this line would never run. Recording the loss any
            # earlier would put a permanent floor under the memory-fidelity SLI for
            # the whole duration of an unrelated outage.
            self._metrics.session_resumed(outcome="fresh_fallback")
            self._needs_history = True
        else:
            self._metrics.session_resumed(outcome="ok")
            # The resumed transcript is the file this client appends to, so run_turn's
            # settle wait measures its growth against the records already in it.
            self._live_sid = resume
            return client
        await self._chat.reply(
            self._channel,
            self._thread_ts,
            "_(I lost my working memory of this thread, so I'm starting fresh from "
            "the thread as it is in Slack.)_",
        )
        return client

    async def _settle(self, sdk_session_id: str, target: int, *, count_reliable: bool) -> None:
        """Wait for the CLI to finish writing this turn to its .jsonl.

        The CLI's transcript writes are write-behind: when `receive_response()`
        returns, the user has their answer but the `assistant` record carrying it is
        typically NOT on disk yet (measured against the real CLI: it catches up on
        its own ~0.5s later, without the client being closed). Archiving at that
        moment persists a transcript whose last turn has no answer in it -- and it is
        silent: a cold worker hydrates that copy, the CLI sees a turn left hanging,
        injects a "Continue from where you left off." turn of its own, and the real
        answer is gone from the durable copy forever.

        Waiting for the count to merely RISE does not fix that, because a turn is not
        one `assistant` record. A real jean turn is a TOOL turn -- persona/identity.py
        mandates that every visible reply goes out through `mcp__jean_slack__reply` --
        and the CLI writes an `assistant` record per assistant message: thinking, each
        tool_use, then the final text. It flushes the early ones MID-TURN, so by the
        time we get here the count is already above any baseline, satisfied by a
        tool_use whose answer is still unwritten. (Worse: land in the gap between a
        tool_use and its tool_result and the archived history ends on an unresolved
        tool call.) So wait for an EXACT `target`: the records already on disk before
        query() plus the AssistantMessages the SDK streamed for this turn -- one per
        record the CLI owes the file (see run_turn).

        Then keep waiting until the file goes quiet, because `system` records trail
        the final `assistant` one by ~0.1s. Quiet means several CONSECUTIVE unchanged
        readings spanning `settle_quiet`: a single unchanged 100ms sample proves
        nothing against a writer that pauses for longer than that between records.

        Bounded: if the timeout expires we archive what is there anyway (an
        incomplete transcript still beats none) and say so loudly. The user already
        has their answer; the turn is never failed over this.

        `count_reliable=False` is run_turn's signal that it streamed zero
        AssistantMessages for a turn that otherwise succeeded -- the structural
        class-name match (see `ASSISTANT_MESSAGE_CLASS_NAME`) found nothing to count,
        most likely because claude_agent_sdk renamed the class out from under it. A
        completed turn always produces at least one `assistant` record, so `target`
        (baseline + 0) is not trustworthy here: trusting it would satisfy `records >=
        target` on the baseline alone and return before the CLI has written anything
        of THIS turn -- the original data-loss bug, resurrected, with a green test
        suite. So we warn loudly and drop the target check entirely, falling back to
        the conservative rule instead: wait for the file to sit quiet for the full
        window regardless of how many records that is. Slower, but it cannot
        silently truncate.
        """
        if not self._local.path(sdk_session_id).exists():
            return  # nothing on disk to settle -- _archive logs that as its own problem
        if not count_reliable:
            logger.warning(
                "could not count assistant messages for this turn on %s/%s (streamed "
                "0 while the turn otherwise succeeded) -- jean cannot know when the "
                "transcript is complete; likely cause: claude_agent_sdk renamed "
                "AssistantMessage, breaking session.py's structural class-name match. "
                "Falling back to waiting for the transcript to go quiet before "
                "archiving.",
                self._channel,
                self._thread_ts,
            )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settle_timeout
        quiet_needed = max(1, math.ceil(self._settle_quiet / self._settle_interval))
        last_size = -1  # no size seen yet, so the first reading can never look "unchanged"
        quiet = 0
        while True:
            # In a thread: this stats and (when the file has grown) re-reads a
            # transcript that may be tens of MB, and the event loop is also serving
            # every other thread's turn on this worker and the approval LISTEN wakeup.
            size, records = await asyncio.to_thread(self._local.sample, sdk_session_id)
            quiet = quiet + 1 if size == last_size else 0
            target_met = records >= target if count_reliable else True
            if target_met and quiet >= quiet_needed:
                return
            if loop.time() >= deadline:
                self._metrics.transcript_incomplete()
                logger.warning(
                    "transcript for %s/%s did not settle within %.1fs (%d assistant "
                    "records on disk, expected %d) -- archiving it anyway, but it may be "
                    "missing this last turn; a worker that resumes it would lose the answer",
                    self._channel,
                    self._thread_ts,
                    self._settle_timeout,
                    records,
                    target,
                )
                return
            last_size = size
            await asyncio.sleep(self._settle_interval)

    async def _archive(self, sdk_session_id: str) -> None:
        """Copy this pod's transcript into the store so any worker can resume it.

        `_archived` means "the store's copy is up to date with our local file for
        `_sid`", and close() reads it to decide whether deleting that local file is
        safe. It is NOT cleared here -- run_turn clears it before query(), which is
        the moment it actually stops being true (see there). Every path out of this
        method that does not reach a successful save() therefore leaves it False.
        """
        self._sid = sdk_session_id
        data = self._local.read(sdk_session_id)
        if data is None:
            # The CLI wrote its transcript somewhere we are not looking: a cli_home
            # or cwd that does not match the CLI's real project dir turns this whole
            # mechanism into a silent no-op (nothing archived, every cold worker
            # starts fresh). This log line is the only signal that would catch it.
            logger.warning(
                "no transcript at %s for %s/%s -- nothing to archive; this thread "
                "will not resume on another worker (is cli_home/cwd correct?)",
                self._local.path(sdk_session_id),
                self._channel,
                self._thread_ts,
            )
            return
        if len(data) > self._max_transcript_bytes:
            logger.warning(
                "transcript for %s/%s is %d bytes (> max %d); not archiving -- this "
                "thread will not resume on another worker",
                self._channel,
                self._thread_ts,
                len(data),
                self._max_transcript_bytes,
            )
            return
        try:
            await self._transcripts.save(self._channel, self._thread_ts, sdk_session_id, data)
            self._archived = True
        except Exception:
            # The turn already succeeded and the user has their answer; failing it
            # now would help no one. Log loudly and keep the local file as the only
            # copy (close() will not delete an unarchived transcript).
            logger.exception(
                "failed to archive transcript for %s/%s", self._channel, self._thread_ts
            )

    async def _deliver(self, final_text: str | None) -> str:
        """Post the turn's final assistant message as the reply.

        Returns the turn outcome it produced, for the metrics label: "ok" when a
        real answer went out, "notice" when there was nothing to say and the
        thread got MUTE_TURN_NOTICE instead, "undelivered" when the post itself
        failed and the thread is silent. run_turn owns the label; this method is
        simply the only place that knows which of the three happened.

        This is the NORMAL path, not a rescue. Models end a turn treating their
        final message as the answer -- that is the overwhelming prior, and it held
        at every effort level tried -- so jean delivers it instead of insisting on a
        tool call it cannot guarantee. The result is byte-identical either way: this
        and `mcp__jean_slack__reply` both go through `chat.reply`, so the same
        markdown-block rendering applies. Only called when the agent did
        NOT speak for itself, so it never double-posts.

        Not best-effort: unlike a status or a reaction this IS the answer, so a
        failure is logged as an error rather than swallowed. Logged at INFO because
        which path delivered the answer is worth knowing and is not a defect; the
        turn log's `spoke=` field is the same signal in aggregate.
        """
        if final_text is not None and final_text.strip() == SILENT_REPLY:
            # The agent chose to say nothing (a scheduled job with nothing for
            # people to read). Honour it: no message, and no "empty turn" notice.
            logger.info("turn on %s/%s ended silently", self._channel, self._thread_ts)
            return "silent"
        if final_text is None:
            logger.warning(
                "turn on %s/%s produced neither a jean_slack call nor any text; posting a "
                "notice so the thread is not left silent",
                self._channel,
                self._thread_ts,
            )
            text = MUTE_TURN_NOTICE
            outcome = "notice"
        else:
            outcome = "ok"
            logger.info(
                "delivered the final assistant message for %s/%s (%d chars)",
                self._channel,
                self._thread_ts,
                len(final_text),
            )
            text = final_text
            named = _named_document(final_text)
            if named:
                # The one thing automatic delivery cannot do. Prose describing a file
                # that never arrived sends the reader hunting for an attachment, so
                # say it plainly rather than leaving them to notice.
                logger.warning(
                    "turn on %s/%s named a file (%s) but never called upload; the thread "
                    "gets the text without the attachment",
                    self._channel,
                    self._thread_ts,
                    named,
                )
                text = f"{final_text}\n\n_(I named `{named}` above but did not attach it — ask and I'll upload it.)_"

        try:
            await self._chat.reply(self._channel, self._thread_ts, text)
        except Exception:
            logger.exception(
                "could not deliver the reply for %s/%s -- this turn is silent",
                self._channel,
                self._thread_ts,
            )
            # Beats "notice": if even the notice failed to post, the thread has
            # nothing in it, which is the worse fact about this turn.
            return "undelivered"
        return outcome

    async def _heads_up_after(self, seconds: float) -> None:
        """Say something in the thread if the turn is still running after `seconds`.

        `set_status` ("is thinking...") only renders in Slack's Assistant pane, so a
        channel shows nothing at all between the question and the answer. Turns here
        routinely run minutes -- 149s for a metrics-and-logs investigation is normal,
        and 99% of that is the model generating tokens, not anything jean can speed
        up. Silence for that long is indistinguishable from being broken, which is
        what it kept getting mistaken for.

        Best-effort: this is a nicety, not the answer, so a Slack failure is logged
        and swallowed rather than allowed to fail the turn.
        """
        try:
            await asyncio.sleep(seconds)
            # Checked AFTER the wait, not before: the approval usually starts part
            # way through the turn, so the state at turn start says nothing.
            parked = False
            with contextlib.suppress(Exception):
                parked = bool(self._approval_pending())
            notice = APPROVAL_WAIT_NOTICE if parked else self._progress_text()
            # Remembered so _show_progress can keep editing it and the turn's end can
            # remove it. An approval-wait notice stays: it tells people whose move it is.
            post = asyncio.ensure_future(self._chat.reply(self._channel, self._thread_ts, notice))
            try:
                ts = await asyncio.shield(post)
            except asyncio.CancelledError:
                # The turn ended while this was on its way to Slack. Cancelling would not
                # unsend it, only lose the ts needed to delete it.
                self._progress_ts = await post
                raise
            if not parked:
                self._progress_ts = ts
        except asyncio.CancelledError:
            raise  # the turn finished first -- nothing to say
        except Exception:
            logger.warning(
                "could not post the slow-turn heads-up for %s/%s",
                self._channel,
                self._thread_ts,
                exc_info=True,
            )

    async def run_turn(self, text: str, *, trigger: str = "human") -> None:
        """Run one turn. `trigger` labels who asked -- "human" for a Slack
        message, "schedule" for a cron firing (ScheduleRunner passes it through
        SessionManager). It is a metrics label only; nothing in the turn behaves
        differently, and it exists so a token bill can be attributed to people
        rather than to cron."""
        self._busy = True
        started = time.monotonic()
        self._turn_started = started
        self._step: str | None = None
        self._progress_ts: str | None = None
        self._rounds = 0
        self._tools = 0
        self._spoke = False
        # Resolved as the turn goes; read by the `finally` block, which is the one
        # place guaranteed to run whether the turn succeeded, was cancelled, or
        # raised. "error" is the honest default: if nothing below reassigns it, the
        # turn did not reach its own end.
        outcome = "error"
        usage: dict[str, Any] | None = None
        cost_usd: float | None = None
        rate_limited = False
        heads_up: asyncio.Task[None] | None = None
        # Nobody is waiting on a scheduled run, so a progress message there is noise.
        if self._slow_turn_seconds > 0 and trigger == "human":
            heads_up = asyncio.create_task(self._heads_up_after(self._slow_turn_seconds))
        await self._chat.set_status(self._channel, self._thread_ts, "is thinking...")
        try:
            # One read of the row serves both reasons a cached client can be wrong.
            row = await self._store.get_session(self._channel, self._thread_ts)
            if self._client is not None:
                # `/mode` may have run since this client was opened -- on this worker
                # or, in the stateless-worker model, on any other one. permission_mode
                # is baked into the client at connect, so honour a change by dropping
                # the cached client; the reconnect below resumes the same sdk session.
                mode_changed = (row.permission_mode if row else None) != self._mode
                # Another worker may also have taken a turn on this thread since we
                # cached this client. A cached client never re-reads the store, so it
                # would answer from a history missing that turn and archive over it.
                # The stored turn_seq is how we notice; _connect then re-hydrates.
                stale = row is None or row.turn_seq != self._seen_seq
                if mode_changed or stale:
                    with contextlib.suppress(Exception):
                        await self.close()
            if self._client is None:
                self._client = await self._connect(row)

            sid: str | None = None
            # Clear `_archived` HERE, not in _archive(): the flag means "the store's
            # copy is up to date with our local file", and query() is the exact
            # moment that stops being true -- the CLI child appends this turn to the
            # local .jsonl while it answers. Clearing it only in _archive() would
            # leave a `True` from the PREVIOUS turn standing over an already-newer
            # local file for the whole turn, so any failure in between (a dropped
            # connection in bump_turn, say) would let close() delete the only copy
            # of a turn the user has already seen. A turn that fails BEFORE the CLI
            # writes anything merely leaves the flag False over a local file that is
            # still identical to the store's -- harmless: we re-archive next turn.
            self._archived = False
            # How many `assistant` records the transcript holds BEFORE this turn: 0 on
            # a fresh session (no file yet), the hydrated count on a resumed one. This
            # turn's records land ON TOP of these, so it is what _settle's target counts
            # up from -- and it is counted against the file `baseline_sid` names, which
            # is why we hold on to that id rather than re-reading `_live_sid` later (the
            # receive loop below overwrites it).
            baseline_sid = self._live_sid
            baseline = (
                (await asyncio.to_thread(self._local.sample, baseline_sid))[1]
                if baseline_sid
                else 0
            )
            assistant_msgs = 0
            spoke = False  # is the answer already in the thread? (see _spoke_after)
            said_anything = False  # did this turn post anything at all, even an ack?
            final_text: str | None = None
            if self._kb_hint is not None and trigger == "human":
                with contextlib.suppress(Exception):
                    hint = await self._kb_hint(text)
                    if hint:
                        text = f"{hint}\n\n{text}"
            if getattr(self, "_needs_history", False):
                self._needs_history = False
                text = await self._with_thread_history(text)
            prompt, nudged = text, False
            while True:
                await self._client.query(prompt)
                async for msg in self._client.receive_response():
                    # The SDK streams one AssistantMessage per `assistant` record the CLI
                    # writes -- so counting them here tells _settle EXACTLY how many records
                    # this turn still owes the .jsonl, instead of guessing. Matched by class
                    # NAME rather than isinstance: session/ is domain code and must not
                    # import claude_agent_sdk (CLAUDE.md's layering rule) -- the SDK reaches
                    # this class only as an injected client_factory, and its messages are
                    # duck-typed exactly like `session_id` is just below. See
                    # ASSISTANT_MESSAGE_CLASS_NAME for what pins this string against the
                    # real SDK class, and _settle's `count_reliable` for what happens at
                    # runtime if it ever drifts.
                    if type(msg).__name__ == ASSISTANT_MESSAGE_CLASS_NAME:
                        assistant_msgs += 1
                        self._rounds = assistant_msgs
                        self._tools += sum(
                            1 for b in _blocks_of(msg) if getattr(b, "name", None) is not None
                        )
                        spoke = _spoke_after(spoke, msg)
                        self._spoke = spoke
                        if _called_a_speaking_tool(msg):
                            said_anything = True
                        await self._show_progress(msg)
                        text = _text_of(msg)
                        if text:
                            # Keep only the latest: earlier text is the model narrating
                            # between tool calls, and posting the running commentary would
                            # dump its working thread on the user. The last message is the
                            # answer.
                            final_text = text
                        if spoke:
                            # Text up to here belongs to what was just said; only text
                            # written after later work can be a separate answer.
                            final_text = None
                    elif type(msg).__name__ == RESULT_MESSAGE_CLASS_NAME:
                        # What the turn cost, and how it failed if it did. Read here
                        # rather than after the loop because the SDK hands it to us
                        # exactly once, on the way past.
                        usage = getattr(msg, "usage", None)
                        cost_usd = getattr(msg, "total_cost_usd", None)
                        if getattr(msg, "is_error", False):
                            status = getattr(msg, "api_error_status", None)
                            if status in RATE_LIMIT_STATUSES:
                                rate_limited = True
                    elif type(msg).__name__ == RATE_LIMIT_EVENT_CLASS_NAME:
                        info = getattr(msg, "rate_limit_info", None)
                        if info is not None:
                            self._metrics.rate_limit(
                                # `rate_limit_type` is optional in the SDK, and a None
                                # label value is rejected by the client library -- which
                                # would raise here, on the turn's happy path, to report
                                # a metric. "unknown" keeps the reading.
                                window=getattr(info, "rate_limit_type", None) or "unknown",
                                utilization=getattr(info, "utilization", None),
                                resets_at=getattr(info, "resets_at", None),
                            )
                    got = getattr(msg, "session_id", None)
                    if got:
                        sid = got
                        self._live_sid = sid  # now we can name the file the CLI is writing
                        await self._store.upsert_session(
                            self._channel, self._thread_ts, sdk_session_id=sid
                        )

                if nudged or spoke or rate_limited or not _is_unfinished(final_text):
                    break
                logger.info(
                    "final message for %s/%s stops at a colon; asking for the rest",
                    self._channel,
                    self._thread_ts,
                )
                # Each query ends in its own result, so count this one before the next.
                self._metrics.tokens(trigger=trigger, usage=usage, cost_usd=cost_usd)
                usage, cost_usd = None, None
                prompt, nudged = UNFINISHED_NUDGE, True

            if heads_up is not None:
                heads_up.cancel()  # the answer is next; "still working" would land after it

            # Only when the stream was intelligible. Zero AssistantMessages means the
            # structural class-name match found nothing (see ASSISTANT_MESSAGE_CLASS_NAME
            # -- most likely an SDK rename), and in that state jean cannot see tool calls
            # either: `spoke` would be False on every turn and this would append the
            # notice to every real reply. Staying quiet is the safe read of "I could not
            # tell"; `_settle`'s count_reliable warning already reports the same fault.
            if spoke or (said_anything and final_text is None):
                # The agent said it itself, through a jean_slack tool -- or said
                # something and then added nothing, which is not an empty turn.
                outcome = "ok"
            elif assistant_msgs:
                outcome = await self._deliver(final_text)
            else:
                # Zero AssistantMessages -- jean deliberately stays quiet here (see
                # above), so nothing reached the thread at all. From the human's side
                # that is indistinguishable from a failed post, and it is counted as
                # one: the answer is missing either way.
                outcome = "undelivered"

            # Precedence, most user-visible failure first (see the design doc):
            # `undelivered` outranks `rate_limited`, because an empty thread is a
            # worse fact than why it is empty. `error` is set by the except path.
            # Without this, a 429 -- which does not raise, it ends the stream with an
            # error result and no text -- would be filed as `notice` and blamed on
            # the prompt.
            if rate_limited and outcome != "undelivered":
                outcome = "rate_limited"

            if sid is not None:
                # Bump BEFORE archiving. The order is load-bearing, not tidiness:
                # these are two separate statements and a connection can drop
                # between them, and the two orders fail in opposite directions.
                #
                #   archive-then-bump: save() lands, bump_turn() fails -> the store
                #     holds the NEW transcript under an OLD turn_seq. Another
                #     worker's cached client still matches that turn_seq, so it
                #     believes it is current, answers from a history missing this
                #     turn, and archives that over the good transcript. Two
                #     divergent histories: corruption.
                #
                #   bump-then-archive (this): bump_turn() lands, save() fails ->
                #     the store holds an OLD transcript under a NEW turn_seq. Every
                #     other worker notices the change, drops its cached client and
                #     re-hydrates a coherent -- if one turn older -- history, while
                #     this worker keeps the newer local file (close() never deletes
                #     an un-archived one) and heals the store on its next turn.
                #     At worst one turn is lost.
                #
                # Losing a turn is recoverable; a corrupted thread is not.
                self._seen_seq = await self._store.bump_turn(self._channel, self._thread_ts)
                # ... but archive nothing until the CLI has actually written this turn:
                # its .jsonl lags the response we have just finished streaming (_settle).
                #
                # The baseline only counts toward the target if it was counted against
                # THIS turn's file. If the id moved (the resume was refused, so the turn
                # ran in a fresh session under a new id), the baseline describes a
                # different .jsonl and is almost certainly too high for this one: keeping
                # it would set an unreachable target, burn the whole settle timeout on
                # every turn, and warn about a truncation that never happened.
                if baseline_sid is not None and baseline_sid != sid:
                    logger.warning(
                        "session id changed mid-turn for %s/%s (%s -> %s); counting this "
                        "turn's transcript from zero",
                        self._channel,
                        self._thread_ts,
                        baseline_sid,
                        sid,
                    )
                    baseline = 0
                # A completed turn always writes at least one `assistant` record
                # (persona/identity.py mandates every reply goes out through a tool
                # call, so a real turn is thinking/tool_use/text at minimum), so
                # `assistant_msgs == 0` here means the structural match above found
                # nothing to count, not that the turn produced nothing. Trusting the
                # target in that case would let _settle return the moment the
                # baseline alone satisfies it -- see `_settle`'s `count_reliable`.
                count_reliable = assistant_msgs > 0
                await self._settle(sid, baseline + assistant_msgs, count_reliable=count_reliable)
                await self._archive(sid)
        except BaseException as exc:
            # Never leave a poisoned, non-None, un-entered client around: if
            # client creation or any step of the turn raised, every later turn
            # on this thread would reuse that same broken client forever.
            # Best-effort tear down and drop it so the next run_turn rebuilds
            # fresh and resumes from the stored sdk_session_id, exactly like
            # the stateless-worker resume path.
            if self._client is not None:
                with contextlib.suppress(Exception):
                    await self._client.__aexit__(None, None, None)
                self._client = None
            if outcome != "error" and isinstance(exc, Exception):
                # The answer was already delivered; only the bookkeeping failed.
                raise AnsweredTurnError(str(exc)) from exc
            raise
        finally:
            self._busy = False
            if heads_up is not None:
                # Cancel first: a "still working" note landing AFTER the answer reads
                # as a second, contradictory turn.
                heads_up.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await heads_up
            if self._progress_ts:
                # The answer is in the thread now; the progress line would only be
                # clutter above it. Best-effort, like posting it was.
                with contextlib.suppress(Exception):
                    await self._chat.delete(self._channel, self._progress_ts)
                self._progress_ts = None
            # One line per turn, whether it succeeded or raised. Without it the only
            # way to answer "how long did that take" was to read the CLI's JSONL
            # transcript or query sessions.turn_seq -- and `ps` on the CLI child is
            # actively misleading, because jean keeps it alive for the whole idle
            # window after the turn, so its elapsed time is session age, not turn
            # duration. `spoke=False` means the agent did not call a jean_slack tool
            # and `_deliver` sent its final message instead -- the normal path, not a
            # fault; it is logged because it is also when `upload` cannot have run.
            elapsed = time.monotonic() - started
            logger.info(
                "turn done %s/%s secs=%.1f rounds=%d tools=%d spoke=%s outcome=%s",
                self._channel,
                self._thread_ts,
                elapsed,
                self._rounds,
                self._tools,
                self._spoke,
                outcome,
            )
            # The same facts as the log line, in a shape Prometheus can aggregate.
            # Here rather than in the `try` so a turn that raised is still counted --
            # a failure rate that only counts successes is not a failure rate. The
            # sink is synchronous by contract (see MetricsSink): an await in a
            # `finally` is a cancellation point, and one here could swallow the
            # exception on its way out.
            self._metrics.turn_done(trigger=trigger, outcome=outcome, seconds=elapsed)
            self._metrics.tokens(trigger=trigger, usage=usage, cost_usd=cost_usd)
            # "" clears the assistant thread status (see slack/client.py).
            await self._chat.set_status(self._channel, self._thread_ts, "")

    async def _show_progress(self, msg: object) -> None:
        """Rewrite the thread's status line ("<Agent> is working · step N: ...") as
        each tool call starts, so a long turn shows what it is doing instead of a
        spinner. Speaking tools are skipped: the human already sees those. At most
        one update per second -- a burst of parallel calls shows its last one.
        Best-effort like every status update (set_status swallows failures)."""
        calls = [(n, i) for n, i in _tool_calls(msg) if n not in SPEAKING_TOOLS]
        if not calls:
            return
        now = time.monotonic()
        name, tool_input = calls[-1]
        self._step = describe(name, tool_input)
        if now - getattr(self, "_status_at", 0.0) < 1.0:
            return
        self._status_at = now
        # Re-asserting the status keeps Slack's "is working" indicator alive past its
        # two-minute timeout. On agent-messaging surfaces Slack ignores the text, so
        # the visible progress is the message edited below.
        await self._chat.set_status(
            self._channel, self._thread_ts, status_line(self._tools, self._step)
        )
        if getattr(self, "_progress_ts", None) and now - getattr(self, "_edited_at", 0.0) >= 3.0:
            self._edited_at = now
            with contextlib.suppress(Exception):
                await self._chat.edit(self._channel, self._progress_ts, self._progress_text())

    async def _with_thread_history(self, text: str) -> str:
        """Prefix a fresh session's first message with the thread so far.

        A session starts fresh when the thread is new to this agent (it was
        mentioned mid-thread) or its transcript is gone (a turn killed before it
        was saved, retention). Either way the agent would otherwise see only the
        newest message and ask people to repeat a brief that sits right above it.
        Best-effort: if Slack will not give the thread back, the turn goes ahead
        with the message alone, as before.
        """
        try:
            messages, truncated = await self._chat.thread_replies(
                self._channel, self._thread_ts, limit=50
            )
        except Exception:  # noqa: BLE001 -- see docstring
            logger.warning(
                "could not read thread history for %s/%s", self._channel, self._thread_ts
            )
            return text
        # The newest message is the one being answered; it is already `text`.
        earlier = messages[:-1]
        if not earlier:
            return text
        lines = []
        for m in earlier:
            who = f"<@{m.user}>" if m.user else "(unknown)"
            files = "".join(f" [file id={f.id} name={f.name!r}]" for f in m.files)
            lines.append(f"[ts={m.ts}] {who}: {m.text}{files}")
        history = "\n".join(lines)
        if len(history) > 30000:
            history = "...(earlier messages trimmed)...\n" + history[-30000:]
        note = " (only the first 50 messages)" if truncated else ""
        return (
            f"<thread-history{note}>\nEarlier messages in this Slack thread, oldest first. "
            "Read them as context; the message to answer follows.\n"
            f"{history}\n</thread-history>\n\n{text}"
        )

    def _progress_text(self) -> str:
        elapsed = int(time.monotonic() - getattr(self, "_turn_started", time.monotonic()))
        minutes, seconds = divmod(elapsed, 60)
        took = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
        step = getattr(self, "_step", None)
        if not step:
            return SLOW_TURN_NOTICE
        return f"_on it \u2014 {took}, step {self._tools}: {step}_"

    async def close(self) -> None:
        if self._client is not None:
            # We are DISCARDING this client (idle sweep, or run_turn's staleness
            # branch mid-turn), so a failing teardown has nothing left to protect:
            # letting it escape would leave `_client` non-None -- poisoning every
            # later turn -- and, on the staleness path, fail the user's turn because
            # tearing down a client we no longer wanted went wrong.
            with contextlib.suppress(Exception):
                await self._client.__aexit__(None, None, None)
            self._client = None
        # Postgres is the durable copy, so a pod need not hoard transcripts for
        # threads it is no longer serving -- but never delete one the store failed
        # to take.
        if self._archived and self._sid is not None:
            self._local.delete(self._sid)
            self._archived = False
