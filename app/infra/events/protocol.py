from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .types import Event


class EventStore(Protocol):

    async def append(self, events: Sequence[Event]) -> None:
        ...

    async def read_run(self, run_id: str) -> list[Event]:
        ...

    async def read_session(self, session_id: str) -> list[Event]:
        ...
