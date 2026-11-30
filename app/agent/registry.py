"""One object per open session, created and reopened through the file store.

A desktop process serves several windows, so the same session must be handed to
each of them as one object: two objects would keep two leaves for one file. The
registry is also the only place that turns a `(cwd, session_id)` pair into a
session, so opening a session in the wrong workspace is an error instead of a
search across directories.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.llm import ModelCatalog, StreamFn
from app.core.tools import ToolRegistry
from app.store.session import SessionRecord, SessionStore, UnknownSession

from .catalog import AgentCatalog
from .config import AgentConfig
from .session import AgentSession


class SessionRegistry:
    """The process's open sessions, keyed by the workspace they belong to."""

    def __init__(
        self,
        *,
        store: SessionStore,
        agents: AgentCatalog,
        stream_fn: StreamFn,
        tools: ToolRegistry,
        models: ModelCatalog | None = None,
        skills_root: Path | None = None,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        self._store = store
        self._agents = agents
        self._stream_fn = stream_fn
        self._tools = tools
        self._models = models
        self._skills_root = skills_root
        self._clock = clock
        self._ids = ids
        self._sessions: dict[tuple[str, str], AgentSession] = {}
        self._opening = asyncio.Lock()

    async def create(self, *, agent_id: str, cwd: str) -> AgentSession:
        """Start a session for a known agent; its file appears on first write."""
        agent = self._agents.get(agent_id)
        record = await self._store.create(agent=agent.id, cwd=cwd)
        return self._build(record, agent)

    async def open(self, *, cwd: str, session_id: str) -> AgentSession:
        """The session with this id in `cwd`, loaded from its file if needed."""
        key = (cwd, session_id)
        async with self._opening:
            opened = self._sessions.get(key)
            if opened is not None:
                return opened
            record = await self._store.find(cwd=cwd, session_id=session_id)
            if record is None:
                raise UnknownSession(
                    f"no session {session_id} in {cwd}; a session belongs to the "
                    "workspace it was created in"
                )
            return self._build(record, self._agents.find(record.agent))

    async def close(self) -> None:
        """Close every session and the files they hold open."""
        for session in list(self._sessions.values()):
            await session.close()
        self._sessions.clear()
        await self._store.close()

    def _build(self, record: SessionRecord, agent: AgentConfig | None) -> AgentSession:
        session = AgentSession(
            store=self._store,
            record=record,
            agent=agent,
            stream_fn=self._stream_fn,
            tools=self._tools,
            models=self._models,
            skills_root=self._skills_root,
            clock=self._clock,
            ids=self._ids,
        )
        self._sessions[(record.cwd, record.id)] = session
        return session


__all__ = ["SessionRegistry"]
