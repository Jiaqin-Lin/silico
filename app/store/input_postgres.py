"""The input queue table: fenced pushes, one-at-a-time claims, per-epoch states."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from app.core.ids import DEFAULT_IDS, IdSource

from .db import Database
from .input import InputKind, InputReason, QueuedInput
from .lease import LeaseLost

COLUMNS = (
    "id, session_id, kind, epoch, content, enqueued_at, taken_at, "
    "status, reason, settled_at"
)

_PUSH = f"""
insert into input_queue (id, session_id, kind, epoch, content, enqueued_at)
select %s, lease.session_id, %s, lease.epoch, %s, now()
from session_lease lease
where lease.session_id = %s and lease.expires_at > now()
returning {COLUMNS}
"""

_TAKE = f"""
update input_queue set taken_at = now(), status = 'placed'
where id = (
    select id from input_queue
    where session_id = %s and kind = %s and epoch = %s and status = 'queued'
    order by ord
    limit 1
    for update skip locked
)
returning {COLUMNS}
"""

_PENDING = f"""
select {COLUMNS} from input_queue
where session_id = %s and status = 'queued' {{filter}}
order by ord
"""

_GET = f"select {COLUMNS} from input_queue where session_id = %s and id = %s"

# A placed message was read by the run; a waiting one never was, so a finished
# run leaves it "too late" rather than answered.
_SETTLE = """
update input_queue set
    status = case when taken_at is null then 'unanswered' else %s end,
    reason = case when taken_at is null then %s else %s end,
    settled_at = now()
where session_id = %s and epoch = %s and status in ('queued', 'placed')
"""

_ABANDON = """
update input_queue set status = 'unanswered', reason = 'aborted', settled_at = now()
where session_id = %s and epoch < %s and status in ('queued', 'placed')
"""


async def insert_input(
    conn: AsyncConnection,
    *,
    input_id: str,
    session_id: str,
    kind: InputKind,
    content: str,
) -> QueuedInput | None:
    cursor = await conn.execute(_PUSH, (input_id, kind, content, session_id))
    row = await cursor.fetchone()
    return to_input(row) if row is not None else None


async def claim_input(
    conn: AsyncConnection, session_id: str, kind: InputKind, *, epoch: int
) -> QueuedInput | None:
    cursor = await conn.execute(_TAKE, (session_id, kind, epoch))
    row = await cursor.fetchone()
    return to_input(row) if row is not None else None


async def select_pending(
    conn: AsyncConnection, session_id: str, *, epoch: int | None = None
) -> list[QueuedInput]:
    if epoch is None:
        cursor = await conn.execute(_PENDING.format(filter=""), (session_id,))
    else:
        cursor = await conn.execute(
            _PENDING.format(filter="and epoch = %s"), (session_id, epoch)
        )
    return [to_input(row) for row in await cursor.fetchall()]


async def select_input(
    conn: AsyncConnection, session_id: str, input_id: str
) -> QueuedInput | None:
    cursor = await conn.execute(_GET, (session_id, input_id))
    row = await cursor.fetchone()
    return to_input(row) if row is not None else None


async def settle_inputs(
    conn: AsyncConnection,
    session_id: str,
    *,
    epoch: int,
    reason: InputReason | None,
) -> int:
    closed = reason if reason is not None else "run_ended"
    cursor = await conn.execute(
        _SETTLE,
        (
            "done" if reason is None else "unanswered",
            closed,
            reason,
            session_id,
            epoch,
        ),
    )
    return cursor.rowcount


async def abandon_inputs(conn: AsyncConnection, session_id: str, *, epoch: int) -> int:
    cursor = await conn.execute(_ABANDON, (session_id, epoch))
    return cursor.rowcount


def to_input(row: dict[str, Any]) -> QueuedInput:
    return QueuedInput(
        id=row["id"],
        session_id=row["session_id"],
        kind=row["kind"],
        epoch=row["epoch"],
        content=row["content"],
        enqueued_at=row["enqueued_at"],
        taken_at=row["taken_at"],
        status=row["status"],
        reason=row["reason"],
        settled_at=row["settled_at"],
    )


class PostgresInputStore:
    def __init__(self, db: Database, *, ids: IdSource = DEFAULT_IDS) -> None:
        self._db = db
        self._ids = ids

    async def push(self, session_id: str, kind: InputKind, content: str) -> QueuedInput:
        async with self._db.transaction() as tx:
            queued = await insert_input(
                tx,
                input_id=self._ids.new_id(),
                session_id=session_id,
                kind=kind,
                content=content,
            )
        if queued is None:
            raise LeaseLost(
                f"session {session_id} has no live run; the message was not queued"
            )
        return queued

    async def take(
        self, session_id: str, kind: InputKind, *, epoch: int
    ) -> QueuedInput | None:
        async with self._db.transaction() as tx:
            return await claim_input(tx, session_id, kind, epoch=epoch)

    async def pending(
        self, session_id: str, *, epoch: int | None = None
    ) -> list[QueuedInput]:
        async with self._db.transaction(readonly=True) as tx:
            return await select_pending(tx, session_id, epoch=epoch)

    async def get(self, session_id: str, input_id: str) -> QueuedInput | None:
        async with self._db.transaction(readonly=True) as tx:
            return await select_input(tx, session_id, input_id)

    async def settle(
        self, session_id: str, *, epoch: int, reason: InputReason | None
    ) -> int:
        async with self._db.transaction() as tx:
            return await settle_inputs(tx, session_id, epoch=epoch, reason=reason)

    async def abandon(self, session_id: str, *, epoch: int) -> int:
        async with self._db.transaction() as tx:
            return await abandon_inputs(tx, session_id, epoch=epoch)


__all__ = ["PostgresInputStore"]
