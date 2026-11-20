from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

from app.core.ids import new_id
from app.core.messages import Message

from .types import Entry, SessionRecord, UnknownEntry, UnknownSession, kind_of


class SessionStore(Protocol):
    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        pass

    async def get(self, session_id: str) -> SessionRecord | None:
        pass

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: str | None = None,
    ) -> list[Entry]:
        pass

    async def entries(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]:
        pass

    async def entry(self, session_id: str, entry_id: str) -> Entry:
        pass

    async def tree(self, session_id: str) -> list[Entry]:
        pass

    async def load(self, session_id: str, *, up_to: str | None = None) -> list[Message]:
        pass

    async def branch(self, session_id: str, entry_id: str | None) -> None:
        pass

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        pass

    async def delete(self, session_id: str) -> None:
        pass


class InMemorySessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self._entries: dict[str, Entry] = {}

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        existing = self._sessions.get(session_id)
        if existing is not None:
            return existing
        record = SessionRecord(id=session_id, agent=agent, model=model)
        self._sessions[session_id] = record
        return record

    async def get(self, session_id: str) -> SessionRecord | None:
        return self._sessions.get(session_id)

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: str | None = None,
    ) -> list[Entry]:
        record = self._require(session_id)
        assigned = list(ids) if ids is not None else [new_id() for _ in messages]
        if len(assigned) != len(messages):
            raise ValueError(f"got {len(assigned)} ids for {len(messages)} messages")

        parent = record.current_entry_id if parent_id is None else parent_id
        if parent is not None:
            self._require_entry(session_id, parent)

        added: list[Entry] = []
        for entry_id, message in zip(assigned, messages, strict=True):
            existing = self._entries.get(entry_id)
            if existing is not None:
                if existing.session_id != session_id:
                    raise ValueError(
                        f"entry id {entry_id} already belongs to session "
                        f"{existing.session_id}"
                    )
                parent = existing.id
                continue
            entry = Entry(
                id=entry_id,
                session_id=session_id,
                parent_id=parent,
                kind=kind_of(message),
                message=message,
            )
            self._entries[entry_id] = entry
            added.append(entry)
            parent = entry_id

        if parent != record.current_entry_id:
            self._sessions[session_id] = replace(
                record, current_entry_id=parent, updated_at=datetime.now(UTC)
            )
        return added

    async def entries(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]:
        record = self._require(session_id)
        cursor = record.current_entry_id if up_to is None else up_to
        path: list[Entry] = []
        seen: set[str] = set()
        while cursor is not None:
            entry = self._entries.get(cursor)
            if entry is None or entry.session_id != session_id:
                raise UnknownEntry(f"entry {cursor} is not in session {session_id}")
            if entry.id in seen:
                raise UnknownEntry(f"entry {entry.id} is its own ancestor")
            seen.add(entry.id)
            path.append(entry)
            cursor = entry.parent_id
        path.reverse()
        return path

    async def load(self, session_id: str, *, up_to: str | None = None) -> list[Message]:
        return [entry.message for entry in await self.entries(session_id, up_to=up_to)]

    async def entry(self, session_id: str, entry_id: str) -> Entry:
        self._require(session_id)
        return self._require_entry(session_id, entry_id)

    async def tree(self, session_id: str) -> list[Entry]:
        self._require(session_id)
        return [
            entry for entry in self._entries.values() if entry.session_id == session_id
        ]

    async def branch(self, session_id: str, entry_id: str | None) -> None:
        record = self._require(session_id)
        if entry_id is not None:
            self._require_entry(session_id, entry_id)
        self._sessions[session_id] = replace(
            record, current_entry_id=entry_id, updated_at=datetime.now(UTC)
        )

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        newest = sorted(
            self._sessions.values(), key=lambda record: record.updated_at, reverse=True
        )
        return newest[:limit]

    async def delete(self, session_id: str) -> None:
        record = self._sessions.pop(session_id, None)
        if record is None:
            return
        self._entries = {
            entry_id: entry
            for entry_id, entry in self._entries.items()
            if entry.session_id != session_id
        }

    def _require(self, session_id: str) -> SessionRecord:
        record = self._sessions.get(session_id)
        if record is None:
            raise UnknownSession(f"no session with id {session_id}")
        return record

    def _require_entry(self, session_id: str, entry_id: str) -> Entry:
        entry = self._entries.get(entry_id)
        if entry is None or entry.session_id != session_id:
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
        return entry
