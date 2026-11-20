from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from app.infra.session.protocol import SessionStore
from app.infra.session.types import SessionError

from .loop import AgentLoop, RunResult
from .profile import AgentProfile


class CannotFork(SessionError):
    pass


class SessionBusy(SessionError):
    pass


class Conversation:
    def __init__(self, *, loop: AgentLoop, store: SessionStore) -> None:
        self._loop = loop
        self._store = store
        self._active: set[str] = set()

    @contextmanager
    def _exclusive(self, session_id: str) -> Iterator[None]:
        if session_id in self._active:
            raise SessionBusy(
                f"session {session_id} is already running; wait for it to finish"
            )
        self._active.add(session_id)
        try:
            yield
        finally:
            self._active.discard(session_id)

    async def say(
        self,
        *,
        session_id: str,
        text: str,
        profile: AgentProfile,
    ) -> RunResult:
        with self._exclusive(session_id):
            return await self._loop.run(
                session_id=session_id,
                user_input=text,
                profile=profile,
            )

    async def fork(
        self,
        *,
        session_id: str,
        from_entry_id: str,
        text: str,
        profile: AgentProfile,
    ) -> RunResult:
        with self._exclusive(session_id):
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
            )
