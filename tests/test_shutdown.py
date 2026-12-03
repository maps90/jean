"""SIGTERM must not silently eat a running turn or leave a dead approval button."""

from __future__ import annotations

import asyncio

from jean.approval.gate import ApprovalGate
from jean.db.memory import MemoryStore
from jean.ports import BY_RESTART
from jean.schedule.runner import ScheduleRunner
from jean.session.manager import SessionManager
from jean.shutdown import RESTART_NOTICE, drain


class _Session:
    busy = True

    def __init__(self, work):
        self._work = work

    async def run_turn(self, text, *, trigger="human"):
        await self._work()


class _Rig:
    def __init__(self, work):
        self.order: list[str] = []
        self.cards: list[str] = []
        self.notices: list[tuple[str, str, str]] = []
        store = MemoryStore()

        async def post(channel, ts, text, blocks):
            return "9.0"

        async def update(channel, ts, text, blocks):
            self.cards.append(text)

        self.gate = ApprovalGate(
            post,
            store,
            update_blocks=update,
            approvers_provider=lambda: [],
            manager_provider=lambda: "U1",
            timeout_seconds=60,
        )
        self.manager = SessionManager(
            session_factory=lambda c, t: _Session(lambda: work(self)), lock=store, idle_seconds=60
        )
        self.schedules = ScheduleRunner(store, self.manager.handle)

    async def drain(self, grace):
        async def stop_intake():
            self.order.append("intake stopped")

        async def notify(channel, ts, text):
            self.notices.append((channel, ts, text))

        await drain(
            stop_intake=stop_intake,
            schedules=self.schedules,
            gate=self.gate,
            manager=self.manager,
            notify=notify,
            grace_seconds=grace,
        )


async def test_a_running_turn_gets_to_finish():
    async def work(rig):
        await asyncio.sleep(0.05)
        rig.order.append("answered")

    rig = _Rig(work)
    turn = asyncio.create_task(rig.manager.handle("C1", "1.0", "hi"))
    await asyncio.sleep(0)
    await rig.drain(grace=5)
    await turn

    assert rig.order == ["intake stopped", "answered"]
    assert rig.notices == []


async def test_a_turn_that_outlasts_the_grace_period_is_told_and_cancelled():
    rig = _Rig(lambda _rig: asyncio.sleep(60))
    turn = asyncio.create_task(rig.manager.handle("C1", "1.0", "hi"))
    await asyncio.sleep(0)
    await rig.drain(grace=0.05)

    assert rig.notices == [("C1", "1.0", RESTART_NOTICE)]
    assert turn.cancelled()


async def test_an_open_approval_is_withdrawn_so_its_turn_can_end():
    decisions = []

    async def work(rig):
        decisions.append(await rig.gate.request("C1", "1.0", "deploy"))
        decisions.append(await rig.gate.request("C1", "1.0", "and again"))

    rig = _Rig(work)
    turn = asyncio.create_task(rig.manager.handle("C1", "1.0", "hi"))
    await asyncio.sleep(0.02)
    await rig.drain(grace=5)
    await turn

    assert [(d.approved, d.by) for d in decisions] == [(False, BY_RESTART)] * 2
    assert rig.cards == ["Not run: deploy"]  # the second was never posted
    assert rig.notices == []
