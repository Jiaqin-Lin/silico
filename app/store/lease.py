"""Session leases: one writer at a time, and an epoch that fences the writes.

A lease is a capability. Whoever holds a live lease for a session may write to
it; every write carries the epoch the lease was granted with, so a holder whose
lease expired is rejected instead of overwriting the new holder's transcript.

The lease row is the only truth about who may write. There is no in-memory
"running" set to fall back on: a process that loses its lease loses its right
to write, whichever process it is.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.core.messages import Message

from .session import CURRENT, Entry, ParentRef, SessionRecord, SessionStore


class LeaseError(Exception):
    pass


class LeaseBusy(LeaseError):
    """Someone else holds a live lease for this session."""


class LeaseLost(LeaseError):
    """The lease this caller held is expired or was taken over."""


@dataclass(frozen=True, slots=True)
class Lease:
    """Proof that `holder` may write to `session_id` while the epoch is current."""

    session_id: str
    holder: str
    epoch: int
    expires_at: datetime


class LeaseStore(Protocol):
    async def acquire(self, session_id: str, *, holder: str, ttl_s: float) -> Lease:
        """Take the session, or raise `LeaseBusy` when a live lease is held."""
        ...

    async def renew(self, lease: Lease, *, ttl_s: float) -> Lease:
        """Push the expiry out, or raise `LeaseLost` when the lease is gone."""
        ...

    async def release(self, lease: Lease) -> None:
        """Expire the lease now; releasing an already-lost lease is a no-op."""
        ...

    async def holds(self, lease: Lease) -> bool:
        """Whether this lease is still live at the epoch it names."""
        ...

    async def live(self, session_id: str) -> Lease | None:
        """The live lease on this session, or None when nobody may write."""
        ...


class LeasedSessionStore:
    """The session store as one lease holder sees it: writes carry the lease.

    Reads pass through. Writes are fenced by the store itself, so an expired
    holder is rejected even if it kept this object.
    """

    def __init__(self, store: SessionStore, lease: Lease) -> None:
        self._store = store
        self.lease = lease

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: ParentRef = CURRENT,
    ) -> list[Entry]:
        return await self._store.append(
            session_id, messages, ids=ids, parent_id=parent_id, lease=self.lease
        )

    async def move_to(self, session_id: str, entry_id: str | None) -> None:
        await self._store.move_to(session_id, entry_id, lease=self.lease)

    async def set_model(self, session_id: str, model: str | None) -> None:
        await self._store.set_model(session_id, model, lease=self.lease)

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        return await self._store.ensure(session_id, agent=agent, model=model)

    async def get(self, session_id: str) -> SessionRecord | None:
        return await self._store.get(session_id)

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        return await self._store.path(session_id, up_to=up_to)

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        return await self._store.messages(session_id, up_to=up_to)

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        return await self._store.get_entry(session_id, entry_id)

    async def all_entries(self, session_id: str) -> list[Entry]:
        return await self._store.all_entries(session_id)

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        return await self._store.list(limit=limit)

    async def delete(self, session_id: str) -> None:
        await self._store.delete(session_id)


__all__ = [
    "Lease",
    "LeaseBusy",
    "LeaseError",
    "LeaseLost",
    "LeaseStore",
    "LeasedSessionStore",
]
