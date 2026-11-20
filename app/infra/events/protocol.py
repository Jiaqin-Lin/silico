"""What an event store promises, with no database in sight.

The same role as `session/protocol.py`, and for the same reason: `sink.py` and
the tests take this type, so neither has to construct a database to be tested.

The difference from `SessionStore` is in what a caller does with a failure.
A session write is part of the run and must land; an event write is a record of
the run and may be lost. Both stores raise when the database refuses them —
deciding that a lost event is acceptable belongs to `sink.py`, not here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .types import Event


class EventStore(Protocol):
    """One session's trace: append-only, ordered by `run_id` and `seq`."""

    async def append(self, events: Sequence[Event]) -> None:
        """Write these events as one transaction, and raise if that fails."""
        ...

    async def read_run(self, run_id: str) -> list[Event]:
        """One run's events, in the order the loop emitted them."""
        ...

    async def read_session(self, session_id: str) -> list[Event]:
        """Every run in the session, interleaved the way they were written."""
        ...
