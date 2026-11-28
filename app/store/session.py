from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, Protocol

from app.core.messages import Message

if TYPE_CHECKING:
    from .lease import Lease

EntryKind = Literal[
    "system",
    "user",
    "assistant",
    "toolResult",
    "compactionSummary",
    "branchSummary",
]


class _Current:
    __slots__ = ()

    def __repr__(self) -> str:
        return "CURRENT"


CURRENT = _Current()
ParentRef = str | None | _Current


class SessionError(Exception):
    pass


class UnknownSession(SessionError):
    pass


class UnknownEntry(SessionError):
    pass


class EntryConflict(SessionError):
    pass


def same_message(left: Message, right: Message) -> bool:
    if type(left) is not type(right):
        return False
    return left.model_dump(exclude={"timestamp"}) == right.model_dump(
        exclude={"timestamp"}
    )


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    session_id: str
    parent_id: str | None
    kind: EntryKind
    message: Message
    created_at: datetime
    ord: int | None = None

    def __post_init__(self) -> None:
        if self.kind != self.message.role:
            raise ValueError(
                f"entry kind {self.kind!r} does not match message role "
                f"{self.message.role!r}"
            )

    @classmethod
    def of(
        cls,
        message: Message,
        *,
        session_id: str,
        entry_id: str,
        parent_id: str | None,
        created_at: datetime,
    ) -> Entry:
        return cls(
            id=entry_id,
            session_id=session_id,
            parent_id=parent_id,
            kind=message.role,
            message=message,
            created_at=created_at,
        )


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    agent: str
    model: str | None = None
    current_entry_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class SessionStore(Protocol):
    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord: ...

    async def get(self, session_id: str) -> SessionRecord | None: ...

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: ParentRef = CURRENT,
        lease: Lease | None = None,
    ) -> list[Entry]: ...

    async def path(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]: ...

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]: ...

    async def get_entry(self, session_id: str, entry_id: str) -> Entry: ...

    async def all_entries(self, session_id: str) -> list[Entry]: ...

    async def move_to(
        self, session_id: str, entry_id: str | None, *, lease: Lease | None = None
    ) -> None: ...

    async def set_model(
        self, session_id: str, model: str | None, *, lease: Lease | None = None
    ) -> None: ...

    async def list(self, *, limit: int = 50) -> list[SessionRecord]: ...

    async def delete(self, session_id: str) -> None: ...
