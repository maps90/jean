from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import asyncpg

from jean.ports import ApprovalDecision, PruneResult, Schedule, SessionRow

logger = logging.getLogger("jean.db")

# How long the stop listener waits before reconnecting after losing Postgres.
_RELISTEN_SECONDS = 5.0


def _epoch(value: datetime | None) -> float | None:
    return None if value is None else value.timestamp()


def _row_to_schedule(r: asyncpg.Record) -> Schedule:
    return Schedule(
        id=r["id"],
        channel=r["channel"],
        thread_ts=r["thread_ts"],
        cron=r["cron"],
        timezone=r["timezone"],
        prompt=r["prompt"],
        created_by=r["created_by"],
        next_run_at=r["next_run_at"].timestamp(),
        last_run_at=_epoch(r["last_run_at"]),
        last_status=r["last_status"],
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
  channel text NOT NULL, thread_ts text NOT NULL,
  sdk_session_id text, permission_mode text,
  last_active_at double precision NOT NULL DEFAULT 0,
  PRIMARY KEY (channel, thread_ts));
CREATE TABLE IF NOT EXISTS approvals (
  id text PRIMARY KEY, channel text NOT NULL, thread_ts text NOT NULL,
  summary text NOT NULL, status text NOT NULL DEFAULT 'pending',
  approved boolean, approver_id text,
  approvers text[] NOT NULL DEFAULT '{}',
  scope text NOT NULL DEFAULT 'once',
  requested_at double precision NOT NULL DEFAULT extract(epoch from now()),
  resolved_at double precision);
ALTER TABLE approvals ADD COLUMN IF NOT EXISTS scope text NOT NULL DEFAULT 'once';
CREATE TABLE IF NOT EXISTS maintenance (
  job text PRIMARY KEY, last_run double precision NOT NULL DEFAULT 0);
-- A transcript cannot exist without its session: the FK below means
-- save() raises ForeignKeyViolationError unless a (channel, thread_ts) row
-- already exists in `sessions` -- callers must upsert_session() first.
-- ON DELETE CASCADE means deleting (or pruning) the session takes its
-- transcript with it; see MemoryStore.prune's matching cascade.
CREATE TABLE IF NOT EXISTS transcripts (
  channel text NOT NULL, thread_ts text NOT NULL,
  sdk_session_id text NOT NULL,
  data bytea NOT NULL,
  raw_bytes bigint NOT NULL DEFAULT 0,
  updated_at double precision NOT NULL DEFAULT extract(epoch from now()),
  PRIMARY KEY (channel, thread_ts),
  FOREIGN KEY (channel, thread_ts) REFERENCES sessions(channel, thread_ts) ON DELETE CASCADE);
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS turn_seq bigint NOT NULL DEFAULT 0;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS engaged_with text;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS locked_by text;
ALTER TABLE sessions ADD COLUMN IF NOT EXISTS locked_at double precision NOT NULL DEFAULT 0;
-- Do NOT drop the dead `engaged` column yet, even though no code reads or
-- writes it. _SCHEMA runs at every worker boot, so a DROP here takes effect
-- the moment the first new pod connects -- while a pod still running the
-- PREVIOUS image has an upsert_session() whose INSERT names `engaged`, so
-- every session write on it would fail with UndefinedColumnError. Worse, a
-- rollback to that image would then be permanently broken, because CREATE
-- TABLE IF NOT EXISTS will not re-add a column to a table that already
-- exists. Leaving it costs nothing: it's NOT NULL DEFAULT false, so the new
-- code's INSERT (which omits it) succeeds on the default. Drop it in a later
-- release, once no pod running the old image can exist.
ALTER TABLE transcripts ALTER COLUMN data SET STORAGE EXTERNAL;
-- No FK to sessions, deliberately: retention prunes sessions after a few days
-- and a weekly schedule must outlive that. A cascade here would delete
-- schedules during routine cleanup, which would read as them vanishing at
-- random weeks after anyone touched them.
CREATE TABLE IF NOT EXISTS schedules (
  id           text PRIMARY KEY,
  channel      text NOT NULL,
  thread_ts    text NOT NULL,
  cron         text NOT NULL,
  timezone     text NOT NULL,
  prompt       text NOT NULL,
  created_by   text NOT NULL,
  next_run_at  timestamptz NOT NULL,
  last_run_at  timestamptz,
  last_status  text,
  created_at   timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS schedules_due ON schedules (next_run_at);
"""


class PostgresStore:
    """asyncpg implementation of SessionStore + TranscriptStore + ApprovalCoordinator
    + MaintenanceStore + ThreadLock.

    Must match MemoryStore's semantics exactly -- see tests/store_behavior.py
    for the shared assertions both adapters satisfy. Cross-worker approvals
    use Postgres LISTEN/NOTIFY (channel `jean_approvals`); per-thread
    serialization uses `pg_advisory_xact_lock`.
    """

    def __init__(self, pool: asyncpg.Pool, dsn: str, schema: str = "public"):
        self._pool = pool
        self._dsn = dsn
        self._schema = schema
        # Namespace the three database-global primitives (a NOTIFY channel and
        # two advisory-lock keys are per-DATABASE, not per-schema) so agents
        # sharing one database don't cross-signal. "public" keeps the historical
        # bare names, so an existing single-agent deployment is byte-for-byte
        # unchanged (no lock/NOTIFY rename mid-rollout).
        suffix = "" if schema == "public" else f"_{schema}"
        self._notify_channel = f"jean_approvals{suffix}"
        self._stop_channel = f"jean_stops{suffix}"
        self._cleanup_key = f"jean_cleanup{suffix}"
        self._lock_prefix = "" if schema == "public" else f"{schema}:"

    @classmethod
    async def connect(
        cls, dsn: str, *, min_size: int = 1, max_size: int = 5, schema: str = "public"
    ) -> PostgresStore:
        """Open the pool. Sizes come from Settings (`JEAN_DB_POOL_MIN/MAX`) so a
        deployment sharing a small managed Postgres can shrink its footprint
        without a rebuild -- see the note on Settings.db_pool_max.

        `schema` (JEAN_DB_SCHEMA) puts this instance's tables in their own
        Postgres schema via search_path, so N agents can share ONE database with
        fully isolated rows and per-schema retention. server_settings applies the
        search_path to every pooled connection at startup; the dedicated
        lock/listen connections set it too (see _connect)."""
        pool = await asyncpg.create_pool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            server_settings={"search_path": schema},
        )
        async with pool.acquire() as c:
            # DDL can't be parameterized; `schema` is a validated lowercase
            # identifier (Settings._valid_schema). Must precede _SCHEMA: with
            # search_path pointing here, CREATE TABLE needs the schema to exist.
            # "public" already exists, so IF NOT EXISTS is a no-op there.
            await c.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
            await c.execute(_SCHEMA)
        return cls(pool, dsn, schema)

    async def _connect(self) -> asyncpg.Connection:
        """A dedicated (non-pooled) connection for the per-thread lock and the
        approval LISTEN -- both must not draw from the shared pool. It carries
        the same search_path so wait()'s approvals query hits this schema."""
        return await asyncpg.connect(self._dsn, server_settings={"search_path": self._schema})

    async def ping(self) -> bool:
        async with self._pool.acquire() as c:
            return (await c.fetchval("SELECT 1")) == 1

    async def close(self) -> None:
        await self._pool.close()

    # ---- SessionStore ----
    async def get_session(self, channel: str, thread_ts: str) -> SessionRow | None:
        r = await self._pool.fetchrow(
            "SELECT * FROM sessions WHERE channel=$1 AND thread_ts=$2", channel, thread_ts
        )
        return (
            None
            if r is None
            else SessionRow(
                channel=r["channel"],
                thread_ts=r["thread_ts"],
                sdk_session_id=r["sdk_session_id"],
                permission_mode=r["permission_mode"],
                last_active_at=r["last_active_at"],
                turn_seq=r["turn_seq"],
                engaged_with=r["engaged_with"],
                locked_by=r["locked_by"],
                locked_at=r["locked_at"],
            )
        )

    async def upsert_session(
        self,
        channel: str,
        thread_ts: str,
        *,
        sdk_session_id: str | None = None,
        permission_mode: str | None = None,
        touch: bool = True,
    ) -> None:
        # COALESCE keeps existing values when a field is not being changed.
        await self._pool.execute(
            """INSERT INTO sessions(channel,thread_ts,sdk_session_id,permission_mode,last_active_at)
               VALUES($1,$2,$3,$4,
                      CASE WHEN $5 THEN extract(epoch from now()) ELSE 0 END)
               ON CONFLICT(channel,thread_ts) DO UPDATE SET
                 sdk_session_id=COALESCE($3, sessions.sdk_session_id),
                 permission_mode=COALESCE($4, sessions.permission_mode),
                 last_active_at=CASE WHEN $5 THEN extract(epoch from now()) ELSE sessions.last_active_at END""",
            channel,
            thread_ts,
            sdk_session_id,
            permission_mode,
            touch,
        )

    async def set_partner(self, channel: str, thread_ts: str, user_id: str | None) -> None:
        # A plain assignment, not COALESCE: $3 = NULL must clear the partner, not
        # mean "keep what's there".
        await self._pool.execute(
            """INSERT INTO sessions(channel,thread_ts,engaged_with,last_active_at)
               VALUES($1,$2,$3,0)
               ON CONFLICT(channel,thread_ts) DO UPDATE SET engaged_with=$3""",
            channel,
            thread_ts,
            user_id,
        )

    async def get_partner(self, channel: str, thread_ts: str) -> str | None:
        return await self._pool.fetchval(
            "SELECT engaged_with FROM sessions WHERE channel=$1 AND thread_ts=$2",
            channel,
            thread_ts,
        )

    async def set_lock(self, channel: str, thread_ts: str, user_id: str | None) -> None:
        await self._pool.execute(
            """INSERT INTO sessions(channel,thread_ts,locked_by,locked_at,last_active_at)
               VALUES($1,$2,$3,extract(epoch from now()),0)
               ON CONFLICT(channel,thread_ts) DO UPDATE
                 SET locked_by=$3, locked_at=extract(epoch from now())""",
            channel,
            thread_ts,
            user_id,
        )

    # ---- Stopping a turn ----  `/stop` may land on any worker; the turn runs on one.
    async def publish_stop(self, channel: str, thread_ts: str) -> None:
        """Tell every worker (this one included) to cancel this thread's turns."""
        await self._pool.execute(
            "SELECT pg_notify($1, $2)", self._stop_channel, json.dumps([channel, thread_ts])
        )

    async def listen_stops(self, on_stop: Callable[[str, str], object]) -> None:
        """Run forever, calling `on_stop(channel, thread_ts)` for each published stop.

        A dropped connection is reconnected rather than raised: this runs as one of
        the server's loops, and a loop that dies takes the whole process down -- too
        high a price for a Postgres blip. Stops sent while reconnecting are lost; the
        person can send `/stop` again."""
        while True:
            try:
                await self._listen_stops_once(on_stop)
                logger.warning("stop listener lost its connection; reconnecting")
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("stop listener failed; reconnecting")
            await asyncio.sleep(_RELISTEN_SECONDS)

    async def _listen_stops_once(self, on_stop: Callable[[str, str], object]) -> None:
        """Listen on one connection until Postgres drops it."""
        lost: asyncio.Future[None] = asyncio.get_running_loop().create_future()

        def _cb(_c, _pid, _chan, payload: str) -> None:
            try:
                channel, thread_ts = json.loads(payload)
            except (ValueError, TypeError):
                logger.warning("ignoring malformed stop payload %r", payload)
                return
            on_stop(channel, thread_ts)

        def _gone(_c) -> None:
            if not lost.done():
                lost.set_result(None)

        conn = await self._connect()
        try:
            conn.add_termination_listener(_gone)
            await conn.add_listener(self._stop_channel, _cb)
            await lost
        finally:
            if not conn.is_closed():
                with contextlib.suppress(Exception):
                    await conn.close()

    async def bump_turn(self, channel: str, thread_ts: str) -> int:
        # INSERT..ON CONFLICT so a bump on a thread with no row yet still works;
        # RETURNING hands back the new value the caller must remember. A newly
        # inserted row is touched (last_active_at=now) so it isn't already
        # older than every retention cutoff before its first real turn; the
        # conflict path leaves last_active_at alone -- the turn's own
        # upsert_session call already touches it.
        return await self._pool.fetchval(
            """INSERT INTO sessions(channel,thread_ts,turn_seq,last_active_at)
               VALUES($1,$2,1,extract(epoch from now()))
               ON CONFLICT(channel,thread_ts) DO UPDATE SET turn_seq=sessions.turn_seq+1
               RETURNING turn_seq""",
            channel,
            thread_ts,
        )

    # ---- TranscriptStore ----  gzip is a storage detail; the port speaks raw bytes.
    #
    # gzip is CPU-bound and this is a single-threaded event loop shared by every
    # thread on the worker (and the health server), so it runs on a thread via
    # asyncio.to_thread -- at the 32 MB cap (JEAN_TRANSCRIPT_MAX_MB) compression
    # takes ~0.7s, which on the loop would stall every other Slack thread's turn
    # and the readiness probe with it. Level 6 rather than gzip's default 9: 9
    # buys a few percent on already-repetitive JSONL for several times the CPU.
    async def save(self, channel: str, thread_ts: str, sdk_session_id: str, data: bytes) -> None:
        blob = await asyncio.to_thread(gzip.compress, data, compresslevel=6)
        await self._pool.execute(
            """INSERT INTO transcripts(channel,thread_ts,sdk_session_id,data,raw_bytes,updated_at)
               VALUES($1,$2,$3,$4,$5,extract(epoch from now()))
               ON CONFLICT(channel,thread_ts) DO UPDATE SET
                 sdk_session_id=$3, data=$4, raw_bytes=$5,
                 updated_at=extract(epoch from now())""",
            channel,
            thread_ts,
            sdk_session_id,
            blob,
            len(data),
        )

    async def load(self, channel: str, thread_ts: str, sdk_session_id: str) -> bytes | None:
        r = await self._pool.fetchrow(
            "SELECT sdk_session_id, data FROM transcripts WHERE channel=$1 AND thread_ts=$2",
            channel,
            thread_ts,
        )
        if r is None or r["sdk_session_id"] != sdk_session_id:
            return None
        return await asyncio.to_thread(gzip.decompress, r["data"])

    # ---- ThreadLock ----  advisory *xact* lock auto-releases on tx end.
    # This is held for the ENTIRE agent turn (per-thread serialization across
    # workers), so it must NOT be drawn from the shared query pool -- doing so
    # would starve short queries (upsert_session/get_partner/...) and, worse,
    # ApprovalCoordinator.wait()'s own pool.acquire() once enough threads are
    # mid-turn (a pool-exhaustion deadlock). Use a dedicated connection instead.
    def __call__(self, channel: str, thread_ts: str):
        return self._lock(channel, thread_ts)

    @asynccontextmanager
    async def _lock(self, channel: str, thread_ts: str):
        key = f"{self._lock_prefix}{channel}:{thread_ts}"
        conn = await self._connect()
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", key)
                yield
        finally:
            await conn.close()

    # ---- ApprovalCoordinator ----  cross-worker via LISTEN/NOTIFY
    async def create(self, approval_id: str, channel: str, thread_ts: str, summary: str) -> None:
        await self._pool.execute(
            "INSERT INTO approvals(id,channel,thread_ts,summary) VALUES($1,$2,$3,$4) "
            "ON CONFLICT(id) DO NOTHING",
            approval_id,
            channel,
            thread_ts,
            summary,
        )

    async def set_approvers(self, approval_id: str, approvers: set[str]) -> None:
        await self._pool.execute(
            "UPDATE approvals SET approvers=$2 WHERE id=$1", approval_id, list(approvers)
        )

    async def approvers_of(self, approval_id: str) -> set[str]:
        v = await self._pool.fetchval("SELECT approvers FROM approvals WHERE id=$1", approval_id)
        return set(v) if v else set()

    async def get_pending(self, approval_id: str) -> tuple[str, str, str] | None:
        r = await self._pool.fetchrow(
            "SELECT channel,thread_ts,summary FROM approvals WHERE id=$1", approval_id
        )
        return None if r is None else (r["channel"], r["thread_ts"], r["summary"])

    async def thread_grant(self, channel: str, thread_ts: str, since: float) -> str | None:
        return await self._pool.fetchval(
            "SELECT approver_id FROM approvals WHERE channel=$1 AND thread_ts=$2 "
            "AND status='approved' AND scope='thread' AND resolved_at >= $3 "
            "ORDER BY resolved_at DESC LIMIT 1",
            channel,
            thread_ts,
            since,
        )

    async def wait(self, approval_id: str, timeout: float) -> ApprovalDecision:
        # Dedicated (non-pooled) connection LISTENs for up to `timeout` (the
        # approval_ttl, e.g. 1800s); a NOTIFY (or an already-resolved row)
        # wakes us. This must NOT be a pool.acquire() -- it would hold a
        # pooled connection for the whole wait, competing with the lock
        # connection and short queries for the same limited pool.
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        conn = await self._connect()
        try:

            def _cb(_c, _pid, _chan, payload):
                if payload == approval_id and not fut.done():
                    fut.set_result(True)

            await conn.add_listener(self._notify_channel, _cb)
            row = await conn.fetchrow(
                "SELECT status,approved,approver_id,scope FROM approvals WHERE id=$1", approval_id
            )
            if row and row["status"] != "pending":
                return ApprovalDecision(
                    bool(row["approved"]), row["approver_id"] or "unknown", row["scope"] or "once"
                )
            try:
                await asyncio.wait_for(fut, timeout)
            except TimeoutError:
                await self.resolve(approval_id, False, "system")
            row = await conn.fetchrow(
                "SELECT approved,approver_id,scope FROM approvals WHERE id=$1", approval_id
            )
            return ApprovalDecision(
                bool(row["approved"]) if row else False,
                (row["approver_id"] if row else None) or "system",
                (row["scope"] if row else None) or "once",
            )
        finally:
            await conn.remove_listener(self._notify_channel, _cb)
            await conn.close()

    async def resolve(self, approval_id: str, approved: bool, by: str, scope: str = "once") -> bool:
        status = await self._pool.fetchval(
            "UPDATE approvals SET status=$2, approved=$3, approver_id=$4, scope=$5, "
            "resolved_at=extract(epoch from now()) "
            "WHERE id=$1 AND status='pending' RETURNING id",
            approval_id,
            "approved" if approved else "denied",
            approved,
            by,
            scope,
        )
        if status is None:
            return False
        await self._pool.execute("SELECT pg_notify($1, $2)", self._notify_channel, approval_id)
        return True

    # ---- MaintenanceStore ----  retention cleanup, swept every cleanup_interval_hours
    async def prune(
        self, *, sessions_older_than: float, approvals_older_than: float
    ) -> PruneResult:
        # One transaction so the two deletes commit together. Resolved
        # approvals carry resolved_at; pending rows have it NULL and are never
        # matched (NULL < cutoff is NULL) -- mirrors MemoryStore exactly.
        async with self._pool.acquire() as c, c.transaction():
            appr = await c.execute(
                "DELETE FROM approvals WHERE resolved_at IS NOT NULL AND resolved_at < $1",
                approvals_older_than,
            )
            sess = await c.execute(
                "DELETE FROM sessions WHERE last_active_at < $1", sessions_older_than
            )
        # asyncpg returns a command tag like "DELETE 3"; the count is the tail.
        return PruneResult(
            approvals_deleted=int(appr.split()[-1]),
            sessions_deleted=int(sess.split()[-1]),
        )

    async def try_claim_cleanup(self, min_interval: float) -> bool:
        # Cross-worker gate: a non-blocking advisory *xact* lock means only one
        # worker holds the claim at a time (the rest return False and skip),
        # and the durable maintenance.last_run row enforces the interval so a
        # restart doesn't re-run early. Lock auto-releases on commit.
        async with self._pool.acquire() as c, c.transaction():
            got = await c.fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtext($1))", self._cleanup_key
            )
            if not got:
                return False
            await c.execute("INSERT INTO maintenance(job) VALUES('cleanup') ON CONFLICT DO NOTHING")
            due = await c.fetchval(
                "SELECT extract(epoch from now()) - last_run >= $1 "
                "FROM maintenance WHERE job='cleanup'",
                min_interval,
            )
            if not due:
                return False
            await c.execute(
                "UPDATE maintenance SET last_run=extract(epoch from now()) WHERE job='cleanup'"
            )
            return True

    # ---- ScheduleStore ----
    async def create_schedule(
        self,
        *,
        channel: str,
        thread_ts: str,
        cron: str,
        timezone: str,
        prompt: str,
        created_by: str,
        next_run_at: float,
    ) -> Schedule:
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                """INSERT INTO schedules
                     (id, channel, thread_ts, cron, timezone, prompt, created_by, next_run_at)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                   RETURNING *""",
                uuid.uuid4().hex,
                channel,
                thread_ts,
                cron,
                timezone,
                prompt,
                created_by,
                datetime.fromtimestamp(next_run_at, UTC),
            )
        return _row_to_schedule(row)

    async def list_schedules(self, channel: str, thread_ts: str) -> list[Schedule]:
        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT * FROM schedules WHERE channel = $1 AND thread_ts = $2 ORDER BY created_at",
                channel,
                thread_ts,
            )
        return [_row_to_schedule(r) for r in rows]

    async def delete_schedule(self, schedule_id: str, channel: str, thread_ts: str) -> bool:
        async with self._pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM schedules WHERE id = $1 AND channel = $2 AND thread_ts = $3",
                schedule_id,
                channel,
                thread_ts,
            )
        return result != "DELETE 0"

    async def claim_due_schedules(
        self, now: float, advance: Callable[[Schedule], float]
    ) -> list[Schedule]:
        claimed: list[Schedule] = []
        async with self._pool.acquire() as conn, conn.transaction():
            # SKIP LOCKED, not a global claim gate: schedules are independent, so
            # workers share the load and two of them cannot take the same row.
            rows = await conn.fetch(
                "SELECT * FROM schedules WHERE next_run_at <= $1 FOR UPDATE SKIP LOCKED",
                datetime.fromtimestamp(now, UTC),
            )
            for r in rows:
                due = _row_to_schedule(r)
                # Advance inside this transaction, before the turn runs: a worker
                # that dies mid-turn loses one firing rather than re-firing on
                # every restart.
                await conn.execute(
                    "UPDATE schedules SET next_run_at = $2 WHERE id = $1",
                    due.id,
                    datetime.fromtimestamp(advance(due), UTC),
                )
                claimed.append(due)
        return claimed

    async def record_run(self, schedule_id: str, *, last_run_at: float, last_status: str) -> None:
        async with self._pool.acquire() as conn:
            await conn.execute(
                "UPDATE schedules SET last_run_at = $2, last_status = $3 WHERE id = $1",
                schedule_id,
                datetime.fromtimestamp(last_run_at, UTC),
                last_status,
            )
