"""The session's write side: every finished message becomes one entry.

The transcript subscribes to the agent's `message_end` events, which is exactly
the moment the interface shows a message, and appends it to the file before the
next listener sees the event. A failed answer that is being replaced by a
compaction is hidden with a `context_edit`, never deleted: the file is only
ever appended to.
"""

from __future__ import annotations

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.events import AgentEvent, MessageEnd
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import AssistantMessage
from app.store.session import (
    ContextEditEntry,
    MessageEntry,
    SessionStore,
)


class Transcript:
    """Writes messages to one session transcript as the run produces them."""

    def __init__(
        self,
        *,
        store: SessionStore,
        session_id: str,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        self._store = store
        self._session_id = session_id
        self._clock = clock
        self._ids = ids
        self._last_assistant_entry_id: str | None = None

    @property
    def last_assistant_entry_id(self) -> str | None:
        """The entry of the newest answer written in this process, if any."""
        return self._last_assistant_entry_id

    async def handle(self, event: AgentEvent) -> None:
        """Store one message when the loop says it is complete."""
        if not isinstance(event, MessageEnd):
            return
        entry_id = self._ids.new_id()
        await self._store.append(
            self._session_id,
            [MessageEntry.of(event.message, entry_id=entry_id)],
        )
        if isinstance(event.message, AssistantMessage):
            self._last_assistant_entry_id = entry_id

    async def hide(self, entry_id: str) -> None:
        """Keep an entry in the file but out of the next model context."""
        await self._store.append(
            self._session_id,
            [
                ContextEditEntry(
                    id=self._ids.new_id(),
                    parent_id=None,
                    timestamp=self._clock.now(),
                    target_id=entry_id,
                )
            ],
        )


__all__ = ["Transcript"]
