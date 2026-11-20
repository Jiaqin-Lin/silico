"""The Postgres transcript store: what the rows mean.

`mapper.py` says what the tables look like; this file says what the store
promises. Each method is one line of intent plus the checks that intent
implies, and the preamble every method needs — an open transaction, a session
that is known to exist — is in `_session` once instead of at the top of nine
methods.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

from psycopg import AsyncConnection

from app.core.ids import new_id
from app.core.messages import Message
from app.infra.db import Database

from . import mapper
from .types import Entry, SessionRecord, UnknownEntry, UnknownSession


class PostgresSessionStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        """The session, created on first use. A later call does not rewrite it."""
        async with self._db.connection() as conn:
            created = await mapper.insert_session(
                conn, session_id, agent=agent, model=model
            )
            return created or await self._require(conn, session_id)

    async def get(self, session_id: str) -> SessionRecord | None:
        """The session, or None. Only `ensure` ever creates one."""
        async with self._db.connection() as conn:
            return await mapper.select_session(conn, session_id)

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: str | None = None,
    ) -> list[Entry]:
        """Add `messages` to the transcript and return the rows that are new.

        They hang below `parent_id` (default: the current entry), each message
        below the one before it, and the session's pointer moves to the last.
        An id that is already taken writes nothing and is not an error: the
        caller named the id before the write, so a retry must not duplicate it.
        """
        assigned = list(ids) if ids is not None else [new_id() for _ in messages]
        if len(assigned) != len(messages):
            raise ValueError(f"got {len(assigned)} ids for {len(messages)} messages")

        async with self._session(session_id) as (conn, record):
            parent = record.current_entry_id if parent_id is None else parent_id
            if parent is not None:
                await self._require_entry(conn, session_id, parent)

            added: list[Entry] = []
            for entry_id, message in zip(assigned, messages, strict=True):
                new = Entry.of(
                    message,
                    session_id=session_id,
                    entry_id=entry_id,
                    parent_id=parent,
                )
                if await mapper.insert_entry(conn, new):
                    added.append(new)
                else:
                    # Taken. Fine only if it is this session's own entry, in
                    # which case the whole call was a retry.
                    await self._require_entry(conn, session_id, entry_id)
                parent = entry_id

            if added:
                await mapper.set_current_entry(conn, session_id, parent)
        return added

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        """The path the model reads: root first, ending at the current entry."""
        async with self._session(session_id) as (conn, record):
            cursor_id = record.current_entry_id if up_to is None else up_to
            if cursor_id is None:
                return []
            entries = await mapper.select_path(conn, session_id, cursor_id)
        if not entries:
            raise UnknownEntry(f"entry {cursor_id} is not in session {session_id}")
        return entries

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        """`path()` with the tree structure dropped, for a prompt."""
        return [entry.message for entry in await self.path(session_id, up_to=up_to)]

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        """One entry, and only if it belongs to this session."""
        async with self._session(session_id) as (conn, _):
            return await self._require_entry(conn, session_id, entry_id)

    async def all_entries(self, session_id: str) -> list[Entry]:
        """Every entry in the session, oldest first, all branches included."""
        async with self._session(session_id) as (conn, _):
            return await mapper.select_entries(conn, session_id)

    async def move_to(self, session_id: str, entry_id: str | None) -> None:
        """Move the pointer, so the next message hangs off `entry_id`."""
        async with self._session(session_id) as (conn, _):
            if entry_id is not None:
                await self._require_entry(conn, session_id, entry_id)
            await mapper.set_current_entry(conn, session_id, entry_id)

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        """The most recently touched sessions, newest first."""
        if limit <= 0:
            raise ValueError("limit must be positive")
        async with self._db.connection() as conn:
            return await mapper.select_recent(conn, limit)

    async def delete(self, session_id: str) -> None:
        """Drop the session and, by cascade, its entries.

        `run_event` is an independent log and is deliberately left alone.
        """
        async with self._db.connection() as conn:
            await mapper.delete_session(conn, session_id)

    @asynccontextmanager
    async def _session(
        self, session_id: str
    ) -> AsyncIterator[tuple[AsyncConnection, SessionRecord]]:
        """One transaction, opened only when the session exists.

        Every method above wants exactly this and none of them should have to
        remember it.
        """
        async with self._db.connection() as conn:
            yield conn, await self._require(conn, session_id)

    async def _require(self, conn: AsyncConnection, session_id: str) -> SessionRecord:
        record = await mapper.select_session(conn, session_id)
        if record is None:
            raise UnknownSession(f"no session with id {session_id}")
        return record

    async def _require_entry(
        self, conn: AsyncConnection, session_id: str, entry_id: str
    ) -> Entry:
        entry = await mapper.select_entry(conn, session_id, entry_id)
        if entry is None:
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
        return entry


__all__ = ["PostgresSessionStore"]
