from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from app.core.ids import new_id
from app.core.messages import Message
from app.infra.db import Database

from .types import Entry, SessionRecord, UnknownEntry, UnknownSession

_MESSAGE = TypeAdapter(Message)

_SESSION_COLUMNS = (
    "id, agent, model, title, parent_session_id, current_entry_id, "
    "created_at, updated_at"
)

_PATH_SQL = """
with recursive path as (
    select id, session_id, parent_id, kind, payload, created_at, 0 as depth
    from entry where id = %s
    union all
    select e.id, e.session_id, e.parent_id, e.kind, e.payload, e.created_at,
           p.depth + 1
    from entry e join path p on e.id = p.parent_id
    where p.depth < 100000
)
select id, session_id, parent_id, kind, payload, created_at
from path order by depth desc
"""


class PostgresSessionStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        async with self._db.connection() as conn:
            record = await self._get(conn, session_id)
            if record is not None:
                return record
            await conn.execute(
                "insert into session (id, agent, model) values (%s, %s, %s) "
                "on conflict (id) do nothing",
                (session_id, agent, model),
            )
            record = await self._get(conn, session_id)
            if record is None:  # pragma: no cover - only if the row vanished
                raise UnknownSession(f"no session with id {session_id}")
            return record

    async def get(self, session_id: str) -> SessionRecord | None:
        async with self._db.connection() as conn:
            return await self._get(conn, session_id)

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: str | None = None,
    ) -> list[Entry]:
        assigned = list(ids) if ids is not None else [new_id() for _ in messages]
        if len(assigned) != len(messages):
            raise ValueError(f"got {len(assigned)} ids for {len(messages)} messages")

        async with self._db.connection() as conn:
            record = await self._get(conn, session_id)
            if record is None:
                raise UnknownSession(f"no session with id {session_id}")

            parent = record.current_entry_id if parent_id is None else parent_id
            if parent is not None:
                await self._require_entry(conn, session_id, parent)

            added: list[Entry] = []
            for entry_id, message in zip(assigned, messages, strict=True):
                entry = Entry(
                    id=entry_id,
                    session_id=session_id,
                    parent_id=parent,
                    kind=message.role,
                    message=message,
                )
                cursor = await conn.execute(
                    "insert into entry "
                    "(id, session_id, parent_id, kind, payload, created_at) "
                    "values (%s, %s, %s, %s, %s, %s) "
                    "on conflict (id) do nothing returning id",
                    (
                        entry.id,
                        entry.session_id,
                        entry.parent_id,
                        entry.kind,
                        Jsonb(message.model_dump(mode="json")),
                        entry.created_at,
                    ),
                )
                if await cursor.fetchone() is None:
                    await self._require_entry(conn, session_id, entry_id)
                else:
                    added.append(entry)
                parent = entry_id

            await conn.execute(
                "update session set current_entry_id = %s, updated_at = now() "
                "where id = %s",
                (parent, session_id),
            )
            return added

    async def entries(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]:
        async with self._db.connection() as conn:
            record = await self._get(conn, session_id)
            if record is None:
                raise UnknownSession(f"no session with id {session_id}")
            cursor_id = record.current_entry_id if up_to is None else up_to
            if cursor_id is None:
                return []
            cursor = await conn.execute(_PATH_SQL, (cursor_id,))
            rows = await cursor.fetchall()
        if not rows:
            raise UnknownEntry(f"entry {cursor_id} is not in session {session_id}")
        entries: list[Entry] = []
        for row in rows:
            if row["session_id"] != session_id:
                raise UnknownEntry(f"entry {row['id']} is not in session {session_id}")
            entries.append(_entry(row))
        return entries

    async def load(self, session_id: str, *, up_to: str | None = None) -> list[Message]:
        return [entry.message for entry in await self.entries(session_id, up_to=up_to)]

    async def entry(self, session_id: str, entry_id: str) -> Entry:
        async with self._db.connection() as conn:
            if await self._get(conn, session_id) is None:
                raise UnknownSession(f"no session with id {session_id}")
            cursor = await conn.execute(
                "select id, session_id, parent_id, kind, payload, created_at "
                "from entry where id = %s and session_id = %s",
                (entry_id, session_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
        return _entry(row)

    async def tree(self, session_id: str) -> list[Entry]:
        async with self._db.connection() as conn:
            if await self._get(conn, session_id) is None:
                raise UnknownSession(f"no session with id {session_id}")
            cursor = await conn.execute(
                "select id, session_id, parent_id, kind, payload, created_at "
                "from entry where session_id = %s order by created_at, id",
                (session_id,),
            )
            rows = await cursor.fetchall()
        return [_entry(row) for row in rows]

    async def branch(self, session_id: str, entry_id: str | None) -> None:
        async with self._db.connection() as conn:
            record = await self._get(conn, session_id)
            if record is None:
                raise UnknownSession(f"no session with id {session_id}")
            if entry_id is not None:
                await self._require_entry(conn, session_id, entry_id)
            await conn.execute(
                "update session set current_entry_id = %s, updated_at = now() "
                "where id = %s",
                (entry_id, session_id),
            )

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        async with self._db.connection() as conn:
            cursor = await conn.execute(
                f"select {_SESSION_COLUMNS} from session "
                "order by updated_at desc limit %s",
                (limit,),
            )
            return [_record(row) for row in await cursor.fetchall()]

    async def delete(self, session_id: str) -> None:
        async with self._db.connection() as conn:
            await conn.execute("delete from session where id = %s", (session_id,))

    async def _get(
        self, conn: AsyncConnection, session_id: str
    ) -> SessionRecord | None:
        cursor = await conn.execute(
            f"select {_SESSION_COLUMNS} from session where id = %s",
            (session_id,),
        )
        row = await cursor.fetchone()
        return _record(row) if row is not None else None

    async def _require_entry(
        self, conn: AsyncConnection, session_id: str, entry_id: str
    ) -> None:
        cursor = await conn.execute(
            "select 1 from entry where id = %s and session_id = %s",
            (entry_id, session_id),
        )
        if await cursor.fetchone() is None:
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")


def _entry(row: dict[str, Any]) -> Entry:
    return Entry(
        id=row["id"],
        session_id=row["session_id"],
        parent_id=row["parent_id"],
        kind=row["kind"],
        message=_MESSAGE.validate_python(dict(row["payload"])),
        created_at=row["created_at"],
    )


def _record(row: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        id=row["id"],
        agent=row["agent"],
        model=row["model"],
        title=row["title"],
        parent_session_id=row["parent_session_id"],
        current_entry_id=row["current_entry_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


__all__ = ["PostgresSessionStore"]
