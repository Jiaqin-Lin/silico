from __future__ import annotations

from collections.abc import Sequence

from app.infra.db import Database

from . import mapper
from .types import Event


class PostgresEventStore:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def append(self, events: Sequence[Event]) -> None:
        async with self._db.connection() as connection:
            await mapper.insert_events(connection, events)

    async def read_run(self, run_id: str) -> list[Event]:
        async with self._db.connection() as connection:
            return await mapper.select_run(connection, run_id)

    async def read_session(self, session_id: str) -> list[Event]:
        async with self._db.connection() as connection:
            return await mapper.select_session(connection, session_id)


__all__ = ["PostgresEventStore"]
