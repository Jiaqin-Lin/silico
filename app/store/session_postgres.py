from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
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
from .projection import entry_message as entry_to_message
from .session import (
    CURRENT,
    BranchSummaryEntry,
    CompactionEntry,
    Entry,
    EntryConflict,
    MessageEntry,
    ParentRef,
    SessionRecord,
    UnknownEntry,
    UnknownSession,
    same_entry,
)

_MESSAGE = TypeAdapter(Message)
SESSION_COLUMNS = "id, agent, model, current_entry_id, created_at, updated_at"
ENTRY_COLUMNS = "id, session_id, parent_id, kind, payload, created_at, ord"

_SELECT_SESSION = f"select {SESSION_COLUMNS} from session where id = %s"
_SELECT_SESSION_FOR_UPDATE = _SELECT_SESSION + " for update"
_SELECT_CURRENT_ENTRY = "select current_entry_id from session where id = %s"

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


async def select_current_entry(conn: AsyncConnection, session_id: str) -> str | None:
    """The stored leaf, read without rebuilding the whole session record."""
    cursor = await conn.execute(_SELECT_CURRENT_ENTRY, (session_id,))
    row = await cursor.fetchone()
    return None if row is None else row["current_entry_id"]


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


async def insert_entry(
    conn: AsyncConnection, session_id: str, entry: Entry
) -> Entry | None:
    kind, payload = entry_kind_and_payload(entry)
    cursor = await conn.execute(
        _INSERT_ENTRY,
        (
            entry.id,
            session_id,
            entry.parent_id,
            kind,
            Jsonb(payload),
            entry.timestamp,
        ),
    )
    row = await cursor.fetchone()
    return to_entry(row) if row is not None else None


def to_entry(row: dict[str, Any]) -> Entry:
    payload = dict(row["payload"])
    if row["kind"] == "compactionSummary":
        return CompactionEntry(
            id=row["id"],
            parent_id=row["parent_id"],
            timestamp=row["created_at"],
            summary=payload["summary"],
            first_kept_entry_id=payload["first_kept_entry_id"],
            tokens_before=payload["tokens_before"],
            read_files=list(payload.get("read_files", [])),
            modified_files=list(payload.get("modified_files", [])),
        )
    if row["kind"] == "branchSummary":
        return BranchSummaryEntry(
            id=row["id"],
            parent_id=row["parent_id"],
            timestamp=row["created_at"],
            summary=payload["summary"],
            from_id=payload.get("from_id"),
            read_files=list(payload.get("read_files", [])),
            modified_files=list(payload.get("modified_files", [])),
        )
    return MessageEntry(
        id=row["id"],
        parent_id=row["parent_id"],
        timestamp=row["created_at"],
        message=_MESSAGE.validate_python(payload),
    )


def entry_kind_and_payload(entry: Entry) -> tuple[str, dict[str, Any]]:
    """The old `kind` column and JSON payload that hold this entry."""
    if isinstance(entry, MessageEntry):
        return entry.message.role, entry.message.model_dump(mode="json")
    if isinstance(entry, CompactionEntry):
        return "compactionSummary", entry.to_message().model_dump(mode="json")
    if isinstance(entry, BranchSummaryEntry):
        return "branchSummary", entry.to_message().model_dump(mode="json")
    raise ValueError(
        f"the Postgres store cannot persist a {entry.type} entry before phase 3"
    )


def to_session(row: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        id=row["id"],
        agent=row["agent"],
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
        entries: Sequence[Entry],
        *,
        parent_id: ParentRef = CURRENT,
        lease: Lease | None = None,
    ) -> list[Entry]:
        if len({entry.id for entry in entries}) != len(entries):
            raise ValueError("entry ids must be unique within one append")

        async with self._db.transaction() as tx:
            await _require_session(tx, session_id, for_update=True)
            await _check_lease(tx, lease)
            parent = (
                await select_current_entry(tx, session_id)
                if parent_id is CURRENT
                else parent_id
            )
            if parent is not None:
                await _require_entry(tx, session_id, parent)

            added: list[Entry] = []
            for entry in entries:
                existing = await select_entry(tx, session_id, entry.id)
                if existing is not None:
                    if not same_entry(existing, entry):
                        raise EntryConflict(
                            f"entry {entry.id} already exists with different content"
                        )
                    parent = existing.id
                    continue

                if isinstance(entry, MessageEntry) and isinstance(
                    entry.message, ToolResultMessage
                ):
                    result = entry.message
                    # A tool call owns its result: retrying the same result under
                    # a new entry id must not write it twice.
                    prior = await select_tool_result(
                        tx, session_id, result.tool_call_id
                    )
                    if prior is not None:
                        if not same_entry(prior, entry):
                            raise EntryConflict(
                                f"tool call {result.tool_call_id} already has a "
                                "different result"
                            )
                        parent = prior.id
                        continue

                candidate = replace(
                    entry, parent_id=parent, timestamp=self._clock.now()
                )
                try:
                    stored = await insert_entry(tx, session_id, candidate)
                except errors.UniqueViolation as exc:
                    if isinstance(entry, MessageEntry) and isinstance(
                        entry.message, ToolResultMessage
                    ):
                        raise EntryConflict(
                            f"tool call {entry.message.tool_call_id} already has "
                            "a result"
                        ) from exc
                    raise
                if stored is None:
                    if await select_entry(tx, session_id, entry.id) is None:
                        raise UnknownEntry(
                            f"entry {entry.id} belongs to another session"
                        )
                    raise EntryConflict(
                        f"entry {entry.id} appeared while appending to {session_id}"
                    )
                added.append(stored)
                parent = entry.id

            if added:
                await set_current_entry(tx, session_id, parent)
        return added

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        async with self._db.transaction(readonly=True) as tx:
            await _require_session(tx, session_id)
            cursor_id = (
                await select_current_entry(tx, session_id) if up_to is None else up_to
            )
            if cursor_id is None:
                return []
            entries = await select_path(tx, session_id, cursor_id)
        if not entries:
            raise UnknownEntry(f"entry {cursor_id} is not in session {session_id}")
        return entries

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        return [
            message
            for entry in await self.path(session_id, up_to=up_to)
            if (message := entry_to_message(entry)) is not None
        ]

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
