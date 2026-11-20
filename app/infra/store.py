"""Conversation storage.

Placeholder for now: messages live in a dict and disappear with the process.
The agent loop only uses this interface, so swapping in a database later does
not touch the loop.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from app.infra.llm import Message


class MessageStore(Protocol):
    async def load(self, session_id: str) -> list[Message]:
        """Return every stored message for a session, oldest first."""

    async def append(self, session_id: str, messages: Sequence[Message]) -> None:
        """Add messages to the end of a session."""


class InMemoryMessageStore:
    def __init__(self) -> None:
        self._sessions: dict[str, list[Message]] = {}

    async def load(self, session_id: str) -> list[Message]:
        return list(self._sessions.get(session_id, []))

    async def append(self, session_id: str, messages: Sequence[Message]) -> None:
        self._sessions.setdefault(session_id, []).extend(messages)
