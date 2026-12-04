from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable

from jean.approval.authz import select_approvers
from jean.persona.model import ApproverEntry
from jean.ports import BY_RESTART, BY_TIMEOUT, ApprovalCoordinator, ApprovalDecision

logger = logging.getLogger("jean.approval")

ACTION_RE = re.compile(r"^jean_appr:(approve|always|thread|deny):(.+)$")

# Slack rejects a section over 3000 chars and a chat.update whose text is over 4000.
# A rejected card means no buttons at all, so long requests are split, not refused.
_SECTION_MAX = 2900
_MAX_SECTIONS = 10
_NOTIFICATION_MAX = 500

# (channel, thread_ts, text, blocks) -> posted message ts. Kept as a plain
# callable (not the concrete Slack client) so approval/ stays free of
# slack_sdk imports (ports & adapters: the domain layer stays infra-free).
PostBlocks = Callable[[str, str, str, list[dict]], Awaitable[str]]
# (channel, ts, text, blocks) -> rewrite an already-posted message in place.
UpdateBlocks = Callable[[str, str, str, list[dict]], Awaitable[None]]
ApproversProvider = Callable[[], list[ApproverEntry]]
ManagerProvider = Callable[[], str | None]


class ApprovalGate:
    """Posts a Block Kit approval request and waits on the ApprovalCoordinator
    port. Authorization (`select_approvers`) and resolution both live in code
    -- the persona/LLM never decides who may approve or self-approves."""

    def __init__(
        self,
        post_blocks: PostBlocks,
        coordinator: ApprovalCoordinator,
        *,
        update_blocks: UpdateBlocks,
        approvers_provider: ApproversProvider,
        timeout_seconds: float,
        manager_provider: ManagerProvider = lambda: None,
        env_approvers: tuple[str, ...] = (),
        thread_grant_seconds: float = 0.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # 0 disables thread grants: no "Approve for this thread" button, and
        # active_grant always answers None.
        self._thread_grant_seconds = thread_grant_seconds
        self._clock = clock
        self._post_blocks = post_blocks
        self._update_blocks = update_blocks
        self._coordinator = coordinator
        self._approvers_provider = approvers_provider
        self._manager_provider = manager_provider
        self._timeout_seconds = timeout_seconds
        self._env_approvers = env_approvers
        # (channel, thread_ts) -> outstanding requests on that thread. Per-worker
        # and best-effort BY DESIGN: it exists only so the turn's slow-turn notice
        # can say "waiting on an approval" instead of "still working", and the
        # worker that is waiting is the same one running the turn. Nothing about
        # correctness depends on it, so it deliberately does not go to Postgres --
        # the decision itself already does.
        self._pending: dict[tuple[str, str], int] = {}
        # Ids being waited on by THIS worker, so a shutdown can settle them.
        self._open: set[str] = set()
        # (channel, thread_ts) -> what was not approved there since it was last collected.
        self._refused: dict[tuple[str, str], list[str]] = {}
        self._stopping = False

    async def shut_down(self) -> None:
        """Settle every request this worker is waiting on. Once the process is gone
        nobody is listening, so a button left behind would accept a click and do
        nothing. Denying it retires the card and lets the turn say what happened."""
        self._stopping = True
        for approval_id in list(self._open):
            await self._coordinator.resolve(approval_id, False, BY_RESTART)

    def pending_for(self, channel: str, thread_ts: str) -> bool:
        """Does this thread have an approval outstanding on THIS worker?"""
        return self._pending.get((channel, thread_ts), 0) > 0

    def take_refused(self, channel: str, thread_ts: str) -> list[str]:
        """What this thread was asked to approve and did not get, then forget it. The agent
        often reaches its goal another way, and the thread should not have to guess whether
        the thing on the card was run."""
        return self._refused.pop((channel, thread_ts), [])

    async def active_grant(self, channel: str, thread_ts: str) -> str | None:
        """Who granted this thread, if a grant is still live; else None."""
        if self._thread_grant_seconds <= 0:
            return None
        since = self._clock() - self._thread_grant_seconds
        return await self._coordinator.thread_grant(channel, thread_ts, since)

    async def request(
        self, channel: str, thread_ts: str, summary: str, *, critical: bool = False
    ) -> ApprovalDecision:
        approvers = select_approvers(
            summary,
            self._approvers_provider(),
            env_fallback=self._env_approvers,
            manager=self._manager_provider(),
        )
        if not approvers:
            # Fail closed, now, rather than posting buttons that authorize
            # nobody: handle_action checks the clicker against this set, so an
            # empty one makes EVERY click "unauthorized" -- the request would
            # hang for the full approval_ttl and then auto-deny as "system",
            # with the thread none the wiser. Say so instead.
            logger.error(
                "no approver resolved for %r in %s/%s -- refusing. Set JEAN_APPROVERS or name "
                "a catch-all approver (or a manager) in IDENTITY.md.",
                summary,
                channel,
                thread_ts,
            )
            await self._post_blocks(
                channel, thread_ts, "Cannot approve: no approver configured.", _no_approver_blocks()
            )
            return ApprovalDecision(False, BY_TIMEOUT)

        if self._stopping:
            return ApprovalDecision(False, BY_RESTART)

        approval_id = uuid.uuid4().hex
        # Row + approver set must exist BEFORE the blocks (which embed
        # approval_id in their action_ids) are posted -- otherwise a click
        # that lands between posting and set_approvers finds no pending row
        # ("gone") or no authorized approvers ("unauthorized") and the
        # request dead-ends at timeout instead of resolving.
        await self._coordinator.create(approval_id, channel, thread_ts, summary)
        await self._coordinator.set_approvers(approval_id, approvers)
        blocks = _build_blocks(
            approval_id,
            summary,
            approvers,
            # A critical request is approved one action at a time: offering a
            # thread grant there would let one click unlock the very calls the
            # grant exists to keep asking about.
            thread_grant_hours=0 if critical else self._thread_grant_seconds / 3600,
            critical=critical,
        )
        key = (channel, thread_ts)
        self._pending[key] = self._pending.get(key, 0) + 1
        self._open.add(approval_id)
        try:
            ts = await self._post_blocks(
                channel, thread_ts, _notification(f"Approval requested: {summary}"), blocks
            )
            if self._stopping:  # shutdown began while this was being set up
                await self._coordinator.resolve(approval_id, False, BY_RESTART)
            decision = await self._coordinator.wait(approval_id, self._timeout_seconds)
        finally:
            self._open.discard(approval_id)
            if self._pending.get(key, 0) <= 1:
                self._pending.pop(key, None)
            else:
                self._pending[key] -= 1
        # The buttons are the clicker's only feedback, so retire them here --
        # on whichever worker is waiting, for every outcome (approve, deny,
        # timeout). Without this the message keeps its live buttons and a
        # decided request looks untouched, so people click it again.
        await self._retire(channel, ts, summary, decision)
        if not decision.approved:
            self._refused.setdefault(key, []).append(_refusal(summary, decision))
        return decision

    async def _retire(
        self, channel: str, ts: str, summary: str, decision: ApprovalDecision
    ) -> None:
        text, blocks = _resolved_message(summary, decision)
        try:
            await self._update_blocks(channel, ts, text, blocks)
        except Exception:  # noqa: BLE001 -- best-effort Slack nicety
            # The decision is already durable in the coordinator and is what
            # the agent acts on; a failed rewrite must not turn it into an
            # error. Loud in the log, harmless to the turn.
            logger.warning("could not rewrite approval message %s/%s", channel, ts, exc_info=True)

    async def handle_action(self, action_id: str, user_id: str) -> str:
        match = ACTION_RE.match(action_id)
        if not match:
            return "gone"
        verb, approval_id = match.group(1), match.group(2)

        pending = await self._coordinator.get_pending(approval_id)
        if pending is None:
            return "gone"

        authorized = await self._coordinator.approvers_of(approval_id)
        if user_id not in authorized:
            return "unauthorized"

        approved = verb != "deny"
        scope = verb if verb in ("always", "thread") else "once"
        resolved = await self._coordinator.resolve(approval_id, approved, user_id, scope)
        if not resolved:
            return "gone"
        return "approved" if approved else "denied"


def _refusal(summary: str, decision: ApprovalDecision) -> str:
    what = " ".join(summary.replace("```", " ").split())
    what = what if len(what) <= 90 else what[:89] + "…"
    why = {BY_TIMEOUT: "nobody answered in time", BY_RESTART: "I restarted first"}.get(
        decision.by, f"denied by <@{decision.by}>"
    )
    return f"Not run: {what} ({why})"


def _notification(text: str) -> str:
    return text if len(text) <= _NOTIFICATION_MAX else text[: _NOTIFICATION_MAX - 1] + "…"


def _summary_sections(headline: str, summary: str) -> list[dict]:
    """The request as one or more section blocks, so an approver reads all of it.
    Splits on a newline where it can, and closes and reopens a code fence that
    straddles a split."""
    pieces: list[str] = []
    rest = f"{headline}\n{summary}"
    while len(rest) > _SECTION_MAX and len(pieces) < _MAX_SECTIONS - 1:
        cut = rest.rfind("\n", 1, _SECTION_MAX)
        cut = cut if cut > _SECTION_MAX // 2 else _SECTION_MAX
        piece, rest = rest[:cut], rest[cut:].removeprefix("\n")
        if piece.count("```") % 2:
            piece, rest = piece + "\n```", "```\n" + rest
        pieces.append(piece)
    if len(rest) > _SECTION_MAX:
        rest = f"{rest[:_SECTION_MAX]}\n… (+{len(rest) - _SECTION_MAX} more chars)"
    pieces.append(rest)
    return [{"type": "section", "text": {"type": "mrkdwn", "text": p}} for p in pieces]


def _no_approver_blocks() -> list[dict]:
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    "*Cannot approve: no approver configured.*\n"
                    "I need a human who is allowed to approve this, and nobody is. "
                    "Name a catch-all approver (or a manager) in `IDENTITY.md`, or set "
                    "`JEAN_APPROVERS`. Not running the action."
                ),
            },
        }
    ]


def _resolved_message(summary: str, decision: ApprovalDecision) -> tuple[str, list[dict]]:
    """The decided form of the request: same summary, no actions block. `by` is
    the sentinel "system" on a timeout -- not a Slack id, so never mention it."""
    if decision.by == BY_RESTART:
        headline, footer = "Not run", "I restarted before this was decided. Ask me again."
    elif decision.by == BY_TIMEOUT:
        headline, footer = "Approval expired", "No answer in time -- treated as denied."
    elif decision.approved and decision.scope == "thread":
        headline = "Approved for this thread"
        footer = (
            f"Approved for this thread by <@{decision.by}> -- further work here runs "
            "without asking, except security-critical actions"
        )
    elif decision.approved and decision.scope == "always":
        headline = "Always-allowed for this session"
        footer = f"Always-allowed by <@{decision.by}>"
    elif decision.approved:
        headline, footer = "Approved", f"Approved by <@{decision.by}>"
    else:
        headline, footer = "Denied", f"Denied by <@{decision.by}>"
    return _notification(f"{headline}: {summary}"), [
        *_summary_sections(f"*{headline}*", summary),
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": footer}],
        },
    ]


def _build_blocks(
    approval_id: str,
    summary: str,
    approvers: set[str],
    *,
    thread_grant_hours: float = 0,
    critical: bool = False,
) -> list[dict]:
    # `approvers` is never empty here -- request() fails closed before this.
    mentions = " ".join(f"<@{uid}>" for uid in sorted(approvers))
    buttons: list[dict] = [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Approve"},
            "style": "primary",
            "action_id": f"jean_appr:approve:{approval_id}",
            "value": approval_id,
        }
    ]
    if thread_grant_hours > 0:
        hours = f"{thread_grant_hours:g}h"
        buttons.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": f"Approve for this thread ({hours})"},
                "action_id": f"jean_appr:thread:{approval_id}",
                "value": approval_id,
            }
        )
    elif not critical:
        # Grants disabled: keep the older session-scoped "Always allow".
        buttons.append(
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "Always allow"},
                "action_id": f"jean_appr:always:{approval_id}",
                "value": approval_id,
            }
        )
    buttons.append(
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Deny"},
            "style": "danger",
            "action_id": f"jean_appr:deny:{approval_id}",
            "value": approval_id,
        }
    )
    headline = "*Approval requested (security-critical)*" if critical else "*Approval requested*"
    return [
        *_summary_sections(headline, summary),
        {"type": "actions", "elements": buttons},
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": f"Approver(s): {mentions}"}],
        },
    ]
