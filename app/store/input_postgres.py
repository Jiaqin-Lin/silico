"""The input queue table: fenced pushes, one-at-a-time claims, per-epoch reads."""

from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection

from app.core.ids import DEFAULT_IDS, IdSource

from .db import Database
from .input import InputKind, QueuedInput
from .lease import LeaseLost

COLUMNS = "id, session_id, kind, epoch, content, enqueued_at, taken_at"

_PUSH = f"""
insert into input_queue (id, session_id, kind, epoch, content, enqueued_at)
select %s, lease.session_id, %s, lease.epoch, %s, now()
from session_lease lease
where lease.session_id = %s and lease.expires_at > now()
returning {COLUMNS}
"""

_TAKE = f"""
update input_queue set taken_at = now()
where id = (
    select id from input_queue
    where session_id = %s and kind = %s and epoch = %s and taken_at is null
    order by ord
    limit 1
    for update skip locked
)
returning {COLUMNS}
"""

_PENDING = f"""
select {COLUMNS} from input_queue
where session_id = %s and taken_at is null {{filter}}
order by ord
"""

_CLEAR = """
delete from input_queue
where session_id = %s and epoch = %s and taken_at is null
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


async def delete_pending(conn: AsyncConnection, session_id: str, *, epoch: int) -> int:
    cursor = await conn.execute(_CLEAR, (session_id, epoch))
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

    async def clear(self, session_id: str, *, epoch: int) -> int:
        async with self._db.transaction() as tx:
            return await delete_pending(tx, session_id, epoch=epoch)


__all__ = ["PostgresInputStore"]
