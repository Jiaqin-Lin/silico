from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .types import Event, RunState, RunStatus


class EventStore(Protocol):
    async def append(self, events: Sequence[Event]) -> None:
        ...

    async def read_run(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        ...

    async def read_session(
        self,
        session_id: str,
        *,
        after_ord: int = 0,
        limit: int | None = None,
    ) -> list[Event]:
        ...

    async def read_run_state(self, run_id: str) -> RunState | None:
        ...

    async def list_runs(
        self,
        session_id: str,
        *,
        status: RunStatus | None = None,
        limit: int = 50,
    ) -> list[RunState]:
        ...
