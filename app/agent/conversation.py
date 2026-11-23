from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from app.infra.session.protocol import SessionStore
from app.infra.session.types import SessionError

from .compaction import CompactionResult
from .interjections import Interjections
from .loop import AgentLoop, RunResult
from .profile import AgentProfile


class CannotFork(SessionError):
    pass


class NotRunning(SessionError):
    pass


class SessionBusy(SessionError):
    pass


class Conversation:
    def __init__(self, *, loop: AgentLoop, store: SessionStore) -> None:
        self._loop = loop
        self._store = store
        self._runs: dict[str, Interjections] = {}

    @contextmanager
    def _exclusive(self, session_id: str) -> Iterator[Interjections]:
        if session_id in self._runs:
            raise SessionBusy(
                f"session {session_id} is already running; wait for it to finish"
            )
        inbox = Interjections()
        self._runs[session_id] = inbox
        try:
            yield inbox
        finally:
            del self._runs[session_id]

    def _inbox(self, session_id: str) -> Interjections:
        inbox = self._runs.get(session_id)
        if inbox is None:
            raise NotRunning(f"session {session_id} is not running")
        return inbox

    def steer(self, session_id: str, text: str) -> None:
        self._inbox(session_id).steer(text)

    def follow_up(self, session_id: str, text: str) -> None:
        self._inbox(session_id).follow_up(text)

    async def say(
        self,
        *,
        session_id: str,
        text: str,
        profile: AgentProfile,
        skill: str | None = None,
    ) -> RunResult:
        with self._exclusive(session_id) as inbox:
            return await self._loop.run(
                session_id=session_id,
                user_input=text,
                profile=profile,
                interjections=inbox,
                skill=skill,
            )

    async def compact(
        self,
        *,
        session_id: str,
        profile: AgentProfile,
        instructions: str | None = None,
    ) -> CompactionResult:
        with self._exclusive(session_id):
            return await self._loop.compact(
                session_id=session_id,
                profile=profile,
                instructions=instructions,
            )

    async def fork(
        self,
        *,
        session_id: str,
        from_entry_id: str,
        text: str,
        profile: AgentProfile,
        skill: str | None = None,
    ) -> RunResult:
        with self._exclusive(session_id) as inbox:
            entry = await self._store.get_entry(session_id, from_entry_id)
            if entry.kind != "assistant":
                raise CannotFork(
                    f"entry {entry.id} is a {entry.kind} message; a fork starts below "
                    "an assistant answer"
                )
            if entry.message.tool_calls:
                raise CannotFork(
                    f"entry {entry.id} is a tool call, not a finished answer; wait for "
                    "the answer it leads to and fork there"
                )
            await self._store.move_to(session_id, from_entry_id)
            return await self._loop.run(
                session_id=session_id,
                user_input=text,
                profile=profile,
                interjections=inbox,
                skill=skill,
            )
