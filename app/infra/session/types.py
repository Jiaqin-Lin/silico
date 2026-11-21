from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from app.core.messages import Message

EntryKind = Literal["system", "user", "assistant", "toolResult"]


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
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # 数据库侧的插入顺序。写入前为 None，读回来才会有值。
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
    ) -> Entry:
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
    current_entry_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
