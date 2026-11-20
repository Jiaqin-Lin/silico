"""What a transcript store promises, with no database in sight.

`AgentLoop` and `Conversation` take this, not `PostgresSessionStore`, so the
policy layer never imports psycopg and never asks which database it has.

The contract below is the whole reason this file exists, and it is checked
rather than described: `tests/test_session_store.py` runs one body of
assertions against both implementations, so the dict-backed store in
`tests/fakes.py` and `postgres.py` are not allowed to disagree about what
"append" means.

Nothing here is implemented. Each docstring says what the call promises —
what it returns, and which errors a caller must be ready for.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.core.messages import Message

from .types import Entry, SessionRecord


class SessionStore(Protocol):
    """One transcript: a tree of entries and a pointer to where it grew last."""

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        """The session, created on first use.

        Idempotent, and a later call does not rewrite the agent or the model:
        the first caller decides what the session is.
        """
        ...

    async def get(self, session_id: str) -> SessionRecord | None:
        """The session, or None. Only `ensure` ever creates one."""
        ...

    async def append(
        self,
        session_id: str,
        messages: Sequence[Message],
        *,
        ids: Sequence[str] | None = None,
        parent_id: str | None = None,
    ) -> list[Entry]:
        """Add messages below `parent_id` (default: the pointer), in order.

        Each message hangs off the one before it, and the pointer ends up on
        the last id. Returns only the entries this call created — an id that
        already exists is skipped rather than duplicated, which makes a retry
        after a timeout harmless.

        Raises `UnknownSession` when there is no such session, `UnknownEntry`
        when `parent_id` or an existing id belongs to someone else, and
        `ValueError` when `ids` and `messages` are different lengths.
        """
        ...

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        """The ancestors of `up_to` (default: the pointer), root first.

        This is what the model reads: one unbranched line, oldest first.
        Empty when the session has no entries yet. Raises `UnknownEntry` when
        `up_to` is not an entry of this session.
        """
        ...

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        """`path()` with the ids and parents dropped, ready for a prompt."""
        ...

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        """One entry, and only if it belongs to this session.

        Raises `UnknownEntry` otherwise, including when the entry exists in a
        different session: an id from one transcript is not a key into another.
        """
        ...

    async def all_entries(self, session_id: str) -> list[Entry]:
        """Every entry, oldest first, all branches — `path()` is one branch."""
        ...

    async def move_to(self, session_id: str, entry_id: str | None) -> None:
        """Point the session at `entry_id`, or at nothing when it is None.

        A write, not a read despite the noun: the next `append()` hangs off the
        new pointer, which is how a fork starts. Raises `UnknownEntry` when the
        entry is not in this session.
        """
        ...

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        """The most recently written sessions, newest first."""
        ...

    async def delete(self, session_id: str) -> None:
        """Remove the session and its entries. No error if it is gone.

        The event trace is a separate log and is not removed with it.
        """
        ...
