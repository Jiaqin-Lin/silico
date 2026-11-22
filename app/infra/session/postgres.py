from __future__ import annotations

from collections.abc import Sequence

from psycopg import AsyncConnection

from app.core.ids import new_id
from app.core.messages import Message
from app.infra.db import Database

from . import mapper
from .types import (
    CURRENT,
    Entry,
    EntryConflict,
    ParentRef,
    SessionRecord,
    UnknownEntry,
    UnknownSession,
    same_message,
)


class PostgresSessionStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        async with self._db.transaction() as tx:
            created = await mapper.insert_session(
                tx, session_id, agent=agent, model=model
            )
            if created is not None:
                return created
            return await _require_session(tx, session_id)

    async def get(self, session_id: str) -> SessionRecord | None:
        async with self._db.transaction(readonly=True) as tx:
            return await mapper.select_session(tx, session_id)

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: ParentRef = CURRENT,
    ) -> list[Entry]:
        assigned = list(ids) if ids is not None else [new_id() for _ in messages]
        if len(assigned) != len(messages):
            raise ValueError(f"got {len(assigned)} ids for {len(messages)} messages")
        if len(set(assigned)) != len(assigned):
            raise ValueError("entry ids must be unique within one append")

        async with self._db.transaction() as tx:
            record = await _require_session(tx, session_id, for_update=True)
            parent = record.current_entry_id if parent_id is CURRENT else parent_id
            if parent is not None:
                await _require_entry(tx, session_id, parent)

            added: list[Entry] = []
            for entry_id, message in zip(assigned, messages, strict=True):
                existing = await mapper.select_entry(tx, session_id, entry_id)
                if existing is not None:
                    if not same_message(existing.message, message):
                        raise EntryConflict(
                            f"entry {entry_id} already exists with different content"
                        )
                    parent = existing.id
                    continue

                candidate = Entry.of(
                    message,
                    session_id=session_id,
                    entry_id=entry_id,
                    parent_id=parent,
                )
                stored = await mapper.insert_entry(tx, candidate)
                if stored is None:
                    if await mapper.select_entry(tx, session_id, entry_id) is None:
                        raise UnknownEntry(
                            f"entry {entry_id} belongs to another session"
                        )
                    raise EntryConflict(
                        f"entry {entry_id} appeared while appending to {session_id}"
                    )
                added.append(stored)
                parent = entry_id

            if added:
                await mapper.set_current_entry(tx, session_id, parent)
        return added

    async def path(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]:
        async with self._db.transaction(readonly=True) as tx:
            record = await _require_session(tx, session_id)
            cursor_id = record.current_entry_id if up_to is None else up_to
            if cursor_id is None:
                return []
            entries = await mapper.select_path(tx, session_id, cursor_id)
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
            return await mapper.select_entries(tx, session_id)

    async def move_to(self, session_id: str, entry_id: str | None) -> None:
        async with self._db.transaction() as tx:
            await _require_session(tx, session_id, for_update=True)
            if entry_id is not None:
                await _require_entry(tx, session_id, entry_id)
            await mapper.set_current_entry(tx, session_id, entry_id)

    async def set_model(self, session_id: str, model: str | None) -> None:
        async with self._db.transaction() as tx:
            await _require_session(tx, session_id, for_update=True)
            await mapper.set_model(tx, session_id, model)

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        async with self._db.transaction(readonly=True) as tx:
            return await mapper.select_recent(tx, limit)

    async def delete(self, session_id: str) -> None:
        async with self._db.transaction() as tx:
            await mapper.delete_session(tx, session_id)


async def _require_session(
    tx: AsyncConnection, session_id: str, *, for_update: bool = False
) -> SessionRecord:
    record = await mapper.select_session(tx, session_id, for_update=for_update)
    if record is None:
        raise UnknownSession(f"no session with id {session_id}")
    return record


async def _require_entry(
    tx: AsyncConnection, session_id: str, entry_id: str
) -> Entry:
    entry = await mapper.select_entry(tx, session_id, entry_id)
    if entry is None:
        raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
    return entry


__all__ = ["PostgresSessionStore"]
