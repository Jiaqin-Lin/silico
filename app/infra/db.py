"""The Postgres connection everything shares.

One pool per process. The session store and the event sink both take it, so a
run opens no more connections than it needs and the schema is created once.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import Settings


class Database:
    """A small wrapper over one connection pool.

    `open()` also creates the tables when they are missing, which is enough for
    one app with one schema. Anything beyond that wants real migrations.
    """

    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool

    @classmethod
    async def open(
        cls,
        dsn: str | None = None,
        *,
        min_size: int = 1,
        max_size: int = 10,
        migrate: bool = True,
    ) -> Database:
        if dsn is None:
            dsn = Settings.from_env().require_database_url()
        pool = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            # Every query here is read by column name; one row shape for all of
            # them beats remembering which cursor returned what.
            kwargs={"row_factory": dict_row},
        )
        await pool.open(wait=True, timeout=15.0)
        database = cls(pool)
        if migrate:
            await database.migrate()
        return database

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        """One transaction. Rows come back as dicts."""
        async with self._pool.connection() as connection:
            yield connection

    async def migrate(self) -> None:
        """Apply `schema.sql`. Safe to run on every start."""
        # Read as a package resource, not a path beside this file: the path
        # form breaks as soon as the package is installed from a wheel.
        sql = (
            resources.files("app.infra")
            .joinpath("schema.sql")
            .read_text(encoding="utf-8")
        )
        async with self._pool.connection() as connection:
            await connection.execute(sql)

    async def close(self) -> None:
        await self._pool.close()
