from __future__ import annotations

from app.infra.session import Entry, SessionError, SessionStore

from .loop import AgentLoop, RunResult
from .profile import AgentProfile


class CannotFork(SessionError):
    pass


class Conversation:
    def __init__(self, *, loop: AgentLoop, store: SessionStore) -> None:
        self._loop = loop
        self._store = store

    async def say(
        self,
        *,
        session_id: str,
        text: str,
        profile: AgentProfile,
    ) -> RunResult:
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
        entry = await self._store.entry(session_id, from_entry_id)
        _require_fork_point(entry)
        await self._store.branch(session_id, from_entry_id)
        return await self._loop.run(
            session_id=session_id,
            user_input=text,
            profile=profile,
        )


def _require_fork_point(entry: Entry) -> None:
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
