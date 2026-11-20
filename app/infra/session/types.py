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


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    agent: str
    model: str | None = None
    title: str | None = None
    parent_session_id: str | None = None
    current_entry_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


def kind_of(message: Message) -> EntryKind:
    return message.role
