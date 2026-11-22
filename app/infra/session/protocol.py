from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.core.messages import Message

from .types import CURRENT, Entry, ParentRef, SessionRecord


class SessionStore(Protocol):
    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        ...

    async def get(self, session_id: str) -> SessionRecord | None:
        ...

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: ParentRef = CURRENT,
    ) -> list[Entry]:
        ...

    async def path(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]:
        ...

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        ...

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        ...

    async def all_entries(self, session_id: str) -> list[Entry]:
        ...

    async def move_to(self, session_id: str, entry_id: str | None) -> None:
        ...

    async def set_model(self, session_id: str, model: str | None) -> None:
        ...

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        ...

    async def delete(self, session_id: str) -> None:
        ...
