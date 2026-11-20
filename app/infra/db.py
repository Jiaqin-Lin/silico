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

# Any stable number: two processes that migrate at once must ask for the same
# lock. 0x72657562 is "reub".
_MIGRATION_LOCK_ID = 0x7265_7562


def _migration_files() -> list[tuple[str, str]]:
    """`(version, sql)` for every file in `migrations/`, in name order.

    The name is the version, so `0002_` runs after `0001_` everywhere, and
    adding a file is the whole procedure for changing the schema.
    """
    root = resources.files("app.infra").joinpath("migrations")
    files = sorted(
        (item for item in root.iterdir() if item.name.endswith(".sql")),
        key=lambda item: item.name,
    )
    return [
        (item.name.removesuffix(".sql"), item.read_text(encoding="utf-8"))
        for item in files
    ]


class Database:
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
        """Apply every pending file once, in name order, and record it.

        The lock is held for the whole pass, so two processes starting
        together take turns instead of both applying 0001.
        """
        async with self._pool.connection() as connection:
            await connection.execute(
                "select pg_advisory_lock(%s)", (_MIGRATION_LOCK_ID,)
            )
            try:
                await self._create_registry(connection)
                applied = await self._applied(connection)
                for version, sql in _migration_files():
                    if version not in applied:
                        await self._apply(connection, version, sql)
            finally:
                await connection.execute(
                    "select pg_advisory_unlock(%s)", (_MIGRATION_LOCK_ID,)
                )

    @staticmethod
    async def _create_registry(connection: AsyncConnection) -> None:
        async with connection.transaction():
            await connection.execute(
                "create table if not exists schema_migrations ("
                "version text primary key, "
                "applied_at timestamptz not null default now())"
            )

    @staticmethod
    async def _applied(connection: AsyncConnection) -> set[str]:
        async with connection.transaction():
            cursor = await connection.execute("select version from schema_migrations")
            return {row["version"] for row in await cursor.fetchall()}

    @staticmethod
    async def _apply(connection: AsyncConnection, version: str, sql: str) -> None:
        """The file's SQL and its version row land together, or not at all."""
        async with connection.transaction():
            await connection.execute(sql)
            await connection.execute(
                "insert into schema_migrations (version) values (%s)",
                (version,),
            )

    async def close(self) -> None:
        await self._pool.close()
