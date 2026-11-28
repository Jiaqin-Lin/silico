from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import AsyncConnection, errors
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import Message, ToolResultMessage

from .db import Database
from .lease import Lease
from .lease_postgres import require_lease
from .session import (
    CURRENT,
    Entry,
    EntryConflict,
    ParentRef,
    SessionRecord,
    UnknownEntry,
    UnknownSession,
    same_message,
)

_MESSAGE = TypeAdapter(Message)
SESSION_COLUMNS = "id, agent, model, current_entry_id, created_at, updated_at"
ENTRY_COLUMNS = "id, session_id, parent_id, kind, payload, created_at, ord"

_SELECT_SESSION = f"select {SESSION_COLUMNS} from session where id = %s"
_SELECT_SESSION_FOR_UPDATE = _SELECT_SESSION + " for update"

_SELECT_RECENT = f"""
select {SESSION_COLUMNS} from session
order by updated_at desc, id
limit %s
"""

_INSERT_SESSION = f"""
insert into session (id, agent, model) values (%s, %s, %s)
on conflict (id) do nothing
returning {SESSION_COLUMNS}
"""

_SET_CURRENT_ENTRY = """
update session set current_entry_id = %s, updated_at = now() where id = %s
"""

_SET_MODEL = """
update session set model = %s, updated_at = now() where id = %s
"""

_DELETE_SESSION = "delete from session where id = %s"

_SELECT_ENTRY = f"""
select {ENTRY_COLUMNS} from entry where id = %s and session_id = %s
"""

_SELECT_TOOL_RESULT = f"""
select {ENTRY_COLUMNS} from entry
where session_id = %s and kind = 'toolResult'
  and payload->>'tool_call_id' = %s
"""

_SELECT_ENTRIES = f"""
select {ENTRY_COLUMNS} from entry
where session_id = %s
order by ord
"""

_SELECT_PATH = f"""
with recursive path as (
    select {ENTRY_COLUMNS}, 0 as depth
    from entry
    where id = %s and session_id = %s
    union all
    select e.id, e.session_id, e.parent_id, e.kind, e.payload, e.created_at,
           e.ord, p.depth + 1
    from entry e join path p on e.id = p.parent_id
    where p.depth < 2000 and e.session_id = %s
)
select {ENTRY_COLUMNS} from path order by depth desc
"""

_INSERT_ENTRY = f"""
insert into entry (id, session_id, parent_id, kind, payload, created_at)
values (%s, %s, %s, %s, %s, %s)
on conflict (id) do nothing
returning {ENTRY_COLUMNS}
"""


async def select_session(
    conn: AsyncConnection, session_id: str, *, for_update: bool = False
) -> SessionRecord | None:
    sql = _SELECT_SESSION_FOR_UPDATE if for_update else _SELECT_SESSION
    cursor = await conn.execute(sql, (session_id,))
    row = await cursor.fetchone()
    return to_session(row) if row is not None else None


async def insert_session(
    conn: AsyncConnection, session_id: str, *, agent: str, model: str | None
) -> SessionRecord | None:
    cursor = await conn.execute(_INSERT_SESSION, (session_id, agent, model))
    row = await cursor.fetchone()
    return to_session(row) if row is not None else None


async def select_recent(conn: AsyncConnection, limit: int) -> list[SessionRecord]:
    cursor = await conn.execute(_SELECT_RECENT, (limit,))
    return [to_session(row) for row in await cursor.fetchall()]


async def set_current_entry(
    conn: AsyncConnection, session_id: str, entry_id: str | None
) -> None:
    await conn.execute(_SET_CURRENT_ENTRY, (entry_id, session_id))


async def set_model(conn: AsyncConnection, session_id: str, model: str | None) -> None:
    await conn.execute(_SET_MODEL, (model, session_id))


async def delete_session(conn: AsyncConnection, session_id: str) -> None:
    await conn.execute(_DELETE_SESSION, (session_id,))


async def select_entry(
    conn: AsyncConnection, session_id: str, entry_id: str
) -> Entry | None:
    cursor = await conn.execute(_SELECT_ENTRY, (entry_id, session_id))
    row = await cursor.fetchone()
    return to_entry(row) if row is not None else None


async def select_tool_result(
    conn: AsyncConnection, session_id: str, tool_call_id: str
) -> Entry | None:
    cursor = await conn.execute(_SELECT_TOOL_RESULT, (session_id, tool_call_id))
    row = await cursor.fetchone()
    return to_entry(row) if row is not None else None


async def select_entries(conn: AsyncConnection, session_id: str) -> list[Entry]:
    cursor = await conn.execute(_SELECT_ENTRIES, (session_id,))
    return [to_entry(row) for row in await cursor.fetchall()]


async def select_path(
    conn: AsyncConnection, session_id: str, entry_id: str
) -> list[Entry]:
    cursor = await conn.execute(_SELECT_PATH, (entry_id, session_id, session_id))
    return [to_entry(row) for row in await cursor.fetchall()]


async def insert_entry(conn: AsyncConnection, entry: Entry) -> Entry | None:
    cursor = await conn.execute(
        _INSERT_ENTRY,
        (
            entry.id,
            entry.session_id,
            entry.parent_id,
            entry.kind,
            Jsonb(entry.message.model_dump(mode="json")),
            entry.created_at,
        ),
    )
    row = await cursor.fetchone()
    return to_entry(row) if row is not None else None


def to_entry(row: dict[str, Any]) -> Entry:
    return Entry(
        id=row["id"],
        session_id=row["session_id"],
        parent_id=row["parent_id"],
        kind=row["kind"],
        message=_MESSAGE.validate_python(dict(row["payload"])),
        created_at=row["created_at"],
        ord=row["ord"],
    )


def to_session(row: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        id=row["id"],
        agent=row["agent"],
        model=row["model"],
        current_entry_id=row["current_entry_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class PostgresSessionStore:
    def __init__(
        self, db: Database, *, clock: Clock = SYSTEM_CLOCK, ids: IdSource = DEFAULT_IDS
    ) -> None:
        self._db = db
        self._clock = clock
        self._ids = ids

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        async with self._db.transaction() as tx:
            created = await insert_session(tx, session_id, agent=agent, model=model)
            if created is not None:
                return created
            return await _require_session(tx, session_id)

    async def get(self, session_id: str) -> SessionRecord | None:
        async with self._db.transaction(readonly=True) as tx:
            return await select_session(tx, session_id)

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: ParentRef = CURRENT,
        lease: Lease | None = None,
    ) -> list[Entry]:
        assigned = (
            list(ids) if ids is not None else [self._ids.new_id() for _ in messages]
        )
        if len(assigned) != len(messages):
            raise ValueError(f"got {len(assigned)} ids for {len(messages)} messages")
        if len(set(assigned)) != len(assigned):
            raise ValueError("entry ids must be unique within one append")

        async with self._db.transaction() as tx:
            record = await _require_session(tx, session_id, for_update=True)
            await _check_lease(tx, lease)
            parent = record.current_entry_id if parent_id is CURRENT else parent_id
            if parent is not None:
                await _require_entry(tx, session_id, parent)

            added: list[Entry] = []
            for entry_id, message in zip(assigned, messages, strict=True):
                existing = await select_entry(tx, session_id, entry_id)
                if existing is not None:
                    if not same_message(existing.message, message):
                        raise EntryConflict(
                            f"entry {entry_id} already exists with different content"
                        )
                    parent = existing.id
                    continue

                # A tool call owns its result: retrying the same result under a
                # new entry id must not write it twice.
                if isinstance(message, ToolResultMessage):
                    prior = await select_tool_result(
                        tx, session_id, message.tool_call_id
                    )
                    if prior is not None:
                        if not same_message(prior.message, message):
                            raise EntryConflict(
                                f"tool call {message.tool_call_id} already has a "
                                "different result"
                            )
                        parent = prior.id
                        continue

                candidate = Entry.of(
                    message,
                    session_id=session_id,
                    entry_id=entry_id,
                    parent_id=parent,
                    created_at=self._clock.now(),
                )
                try:
                    stored = await insert_entry(tx, candidate)
                except errors.UniqueViolation as exc:
                    if isinstance(message, ToolResultMessage):
                        raise EntryConflict(
                            f"tool call {message.tool_call_id} already has a result"
                        ) from exc
                    raise
                if stored is None:
                    if await select_entry(tx, session_id, entry_id) is None:
                        raise UnknownEntry(
                            f"entry {entry_id} belongs to another session"
                        )
                    raise EntryConflict(
                        f"entry {entry_id} appeared while appending to {session_id}"
                    )
                added.append(stored)
                parent = entry_id

            if added:
                await set_current_entry(tx, session_id, parent)
        return added

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        async with self._db.transaction(readonly=True) as tx:
            record = await _require_session(tx, session_id)
            cursor_id = record.current_entry_id if up_to is None else up_to
            if cursor_id is None:
                return []
            entries = await select_path(tx, session_id, cursor_id)
        if not entries:
            raise UnknownEntry(f"entry {cursor_id} is not in session {session_id}")
        return entries

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        return [entry.message for entry in await self.path(session_id, up_to=up_to)]

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        async with self._db.transaction(readonly=True) as tx:
            await _require_session(tx, session_id)
            return await _require_entry(tx, session_id, entry_id)

    async def all_entries(self, session_id: str) -> list[Entry]:
        async with self._db.transaction(readonly=True) as tx:
            await _require_session(tx, session_id)
            return await select_entries(tx, session_id)

    async def move_to(
        self, session_id: str, entry_id: str | None, *, lease: Lease | None = None
    ) -> None:
        async with self._db.transaction() as tx:
            await _require_session(tx, session_id, for_update=True)
            await _check_lease(tx, lease)
            if entry_id is not None:
                await _require_entry(tx, session_id, entry_id)
            await set_current_entry(tx, session_id, entry_id)

    async def set_model(
        self, session_id: str, model: str | None, *, lease: Lease | None = None
    ) -> None:
        async with self._db.transaction() as tx:
            await _require_session(tx, session_id, for_update=True)
            await _check_lease(tx, lease)
            await set_model(tx, session_id, model)

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        async with self._db.transaction(readonly=True) as tx:
            return await select_recent(tx, limit)

    async def delete(self, session_id: str) -> None:
        async with self._db.transaction() as tx:
            await delete_session(tx, session_id)


async def _check_lease(tx: AsyncConnection, lease: Lease | None) -> None:
    if lease is not None:
        await require_lease(tx, lease)


async def _require_session(
    tx: AsyncConnection, session_id: str, *, for_update: bool = False
) -> SessionRecord:
    record = await select_session(tx, session_id, for_update=for_update)
    if record is None:
        raise UnknownSession(f"no session with id {session_id}")
    return record


async def _require_entry(tx: AsyncConnection, session_id: str, entry_id: str) -> Entry:
    entry = await select_entry(tx, session_id, entry_id)
    if entry is None:
        raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
    return entry


__all__ = ["PostgresSessionStore"]
