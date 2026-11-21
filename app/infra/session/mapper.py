from __future__ import annotations

from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter

from app.core.messages import Message

from .types import Entry, SessionRecord

_MESSAGE = TypeAdapter(Message)

SESSION_COLUMNS = "id, agent, model, current_entry_id, created_at, updated_at"
ENTRY_COLUMNS = "id, session_id, parent_id, kind, payload, created_at"

_SELECT_SESSION = f"select {SESSION_COLUMNS} from session where id = %s"

_SELECT_RECENT = f"""
select {SESSION_COLUMNS} from session
order by updated_at desc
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

_DELETE_SESSION = "delete from session where id = %s"

_SELECT_ENTRY = f"""
select {ENTRY_COLUMNS} from entry where id = %s and session_id = %s
"""

_SELECT_ENTRIES = f"""
select {ENTRY_COLUMNS} from entry
where session_id = %s
order by created_at, id
"""

_SELECT_PATH = f"""
with recursive path as (
    select {ENTRY_COLUMNS}, 0 as depth
    from entry
    where id = %s and session_id = %s
    union all
    select e.id, e.session_id, e.parent_id, e.kind, e.payload, e.created_at,
           p.depth + 1
    from entry e join path p on e.id = p.parent_id
    where p.depth < 100000 and e.session_id = %s
)
select {ENTRY_COLUMNS} from path order by depth desc
"""

_INSERT_ENTRY = """
insert into entry (id, session_id, parent_id, kind, payload, created_at)
values (%s, %s, %s, %s, %s, %s)
on conflict (id) do nothing
returning id
"""


async def select_session(
    conn: AsyncConnection, session_id: str
) -> SessionRecord | None:
    cursor = await conn.execute(_SELECT_SESSION, (session_id,))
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


async def delete_session(conn: AsyncConnection, session_id: str) -> None:
    await conn.execute(_DELETE_SESSION, (session_id,))


async def select_entry(
    conn: AsyncConnection, session_id: str, entry_id: str
) -> Entry | None:
    cursor = await conn.execute(_SELECT_ENTRY, (entry_id, session_id))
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


async def insert_entry(conn: AsyncConnection, entry: Entry) -> bool:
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
    return await cursor.fetchone() is not None


def to_entry(row: dict[str, Any]) -> Entry:
    return Entry(
        id=row["id"],
        session_id=row["session_id"],
        parent_id=row["parent_id"],
        kind=row["kind"],
        message=_MESSAGE.validate_python(dict(row["payload"])),
        created_at=row["created_at"],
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
