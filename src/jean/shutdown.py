from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from jean.approval.gate import ApprovalGate
from jean.schedule.runner import ScheduleRunner
from jean.session.manager import SessionManager

logger = logging.getLogger("jean.shutdown")

RESTART_NOTICE = (
    "I was restarted before I could finish this. Mention me again and I'll pick it up from here."
)
# Bounds on each cleanup step, so a hung Slack call cannot eat the whole grace period.
_STEP_SECONDS = 3.0


async def drain(
    *,
    stop_intake: Callable[[], Awaitable[None]],
    schedules: ScheduleRunner,
    gate: ApprovalGate,
    manager: SessionManager,
    notify: Callable[[str, str, str], Awaitable[object]],
    grace_seconds: float,
) -> None:
    """Finish what is running before the process goes away.

    Intake stops first, so Slack sends new messages to another worker. Approvals are
    settled next, because a turn parked on one would otherwise hold the whole grace
    period. Whatever is still running at the end is told so in its thread: an answer
    that silently never comes is the worst outcome of a restart.
    """
    deadline = time.monotonic() + grace_seconds
    logger.info("shutting down: draining turns for up to %.0fs", grace_seconds)
    schedules.stop()
    await _bounded(stop_intake(), "closing the Slack connection")
    await _bounded(gate.shut_down(), "settling open approvals")

    unfinished = await manager.wait_idle(max(0.0, deadline - time.monotonic()))
    if not unfinished:
        logger.info("shutdown: all turns finished")
        return
    logger.warning("shutdown: %d thread(s) cut off: %s", len(unfinished), unfinished)
    await _bounded(
        asyncio.gather(
            *(notify(channel, ts, RESTART_NOTICE) for channel, ts in unfinished),
            return_exceptions=True,
        ),
        "telling cut-off threads",
    )
    await manager.cancel_all(_STEP_SECONDS)


async def _bounded(step: Awaitable[object], what: str) -> None:
    try:
        await asyncio.wait_for(step, _STEP_SECONDS)
    except Exception:
        logger.warning("shutdown: %s failed", what, exc_info=True)
