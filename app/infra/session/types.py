from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from app.core.messages import Message

EntryKind = Literal["system", "user", "assistant", "toolResult"]


class SessionError(Exception):
    pass


class UnknownSession(SessionError):
    pass


class UnknownEntry(SessionError):
    pass


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    session_id: str
    parent_id: str | None
    kind: EntryKind
    message: Message
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def of(
        cls,
        message: Message,
        *,
        session_id: str,
        entry_id: str,
        parent_id: str | None,
    ) -> Entry:
        """An entry named by the caller, so the id exists before the row does."""
        return cls(
            id=entry_id,
            session_id=session_id,
            parent_id=parent_id,
            kind=message.role,
            message=message,
        )


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    agent: str
    model: str | None = None
    title: str | None = None
    current_entry_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
