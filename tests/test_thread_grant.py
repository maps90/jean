from __future__ import annotations

import asyncio
import time

from jean.approval.gate import ApprovalGate
from jean.db.memory import MemoryStore
from jean.persona.model import ApproverEntry


def _gate(
    store: MemoryStore, now: list[float], posted: list[list[dict]], ready: asyncio.Event
) -> ApprovalGate:
    async def post_blocks(channel, thread_ts, text, blocks):
        posted.append(blocks)
        ready.set()
        return "1.1"

    async def update_blocks(channel, ts, text, blocks):
        return None

    return ApprovalGate(
        post_blocks,
        store,
        update_blocks=update_blocks,
        approvers_provider=lambda: [ApproverEntry(user_id="U1", scope="", catchall=True)],
        timeout_seconds=5,
        thread_grant_seconds=8 * 3600,
        clock=lambda: now[0],
    )


def _action_ids(blocks: list[dict]) -> list[str]:
    actions = next(b for b in blocks if b["type"] == "actions")
    return [e["action_id"] for e in actions["elements"]]


async def test_approve_for_thread_grants_until_it_expires():
    store, now, posted, ready = MemoryStore(), [1000.0], [], asyncio.Event()
    gate = _gate(store, now, posted, ready)

    pending = asyncio.create_task(gate.request("C1", "9.0", "install matplotlib"))
    await ready.wait()
    thread_action = next(a for a in _action_ids(posted[0]) if ":thread:" in a)
    # MemoryStore stamps resolved_at with real time; line the fake clock up with it.
    now[0] = time.time()
    assert await gate.handle_action(thread_action, "U1") == "approved"
    decision = await pending
    assert decision.approved and decision.scope == "thread"

    assert await gate.active_grant("C1", "9.0") == "U1"
    assert await gate.active_grant("C1", "other-thread") is None
    now[0] += 8 * 3600 + 1
    assert await gate.active_grant("C1", "9.0") is None


async def test_critical_request_offers_no_thread_grant():
    store, now, posted, ready = MemoryStore(), [1000.0], [], asyncio.Event()
    gate = _gate(store, now, posted, ready)
    pending = asyncio.create_task(gate.request("C1", "9.0", "kubectl apply", critical=True))
    await ready.wait()
    ids = _action_ids(posted[0])
    assert not any(":thread:" in a or ":always:" in a for a in ids)
    await gate.handle_action(ids[0], "U1")
    await pending
