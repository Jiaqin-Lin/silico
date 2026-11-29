from __future__ import annotations

import contextlib
import hashlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

logger = logging.getLogger(__name__)

_MIGRATION_LOCK_ID = 0x7265_7562
_APPLICATION_NAME = "reuben-agent"


class MigrationError(RuntimeError): ...


def _migration_files() -> list[tuple[str, str, str]]:
    root = resources.files("app.store").joinpath("migrations")
    files = sorted(
        (item for item in root.iterdir() if item.name.endswith(".sql")),
        key=lambda item: item.name,
    )
    files_with_body: list[tuple[str, str, str]] = []
    for item in files:
        sql = item.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        files_with_body.append((item.name.removesuffix(".sql"), sql, checksum))
    return files_with_body


class Database:
    def __init__(self, pool: AsyncConnectionPool) -> None:
        self._pool = pool
        self._closed = False

    @classmethod
    async def open(
        cls,
        dsn: str | None = None,
        *,
        min_size: int = 1,
        max_size: int = 10,
        acquire_timeout_s: float = 10.0,
        max_idle_s: float = 300.0,
        max_lifetime_s: float = 3600.0,
        migrate: bool = True,
    ) -> Database:
        if dsn is None:
            dsn = os.getenv("DATABASE_URL")
            if not dsn:
                raise RuntimeError(
                    "DATABASE_URL is not set; the Postgres store is going away, "
                    "but tests still need it to reach a database"
                )
        pool = AsyncConnectionPool(
            dsn,
            min_size=min_size,
            max_size=max_size,
            open=False,
            timeout=acquire_timeout_s,
            max_idle=max_idle_s,
            max_lifetime=max_lifetime_s,
            kwargs={
                "row_factory": dict_row,
                "application_name": _APPLICATION_NAME,
            },
        )
        await pool.open(wait=True, timeout=15.0)
        database = cls(pool)
        try:
            if migrate:
                await database.migrate()
        except BaseException:
            await database.close()
            raise

        return database

    @asynccontextmanager
    async def transaction(
        self, *, readonly: bool = False
    ) -> AsyncIterator[AsyncConnection]:
        if self._closed:
            raise RuntimeError("database is closed")
        async with (
            self._pool.connection() as connection,
            connection.transaction(),
        ):
            if readonly:
                await connection.execute("set transaction read only")
            yield connection

    async def migrate(self) -> None:
        if self._closed:
            raise RuntimeError("database is closed")
        async with self._pool.connection() as lock:
            await lock.set_autocommit(True)
            try:
                await lock.execute("select pg_advisory_lock(%s)", (_MIGRATION_LOCK_ID,))
                try:
                    await self._apply_pending()
                finally:
                    await lock.execute(
                        "select pg_advisory_unlock(%s)", (_MIGRATION_LOCK_ID,)
                    )
            finally:
                with contextlib.suppress(Exception):
                    await lock.set_autocommit(False)

    async def _apply_pending(self) -> None:
        async with self._pool.connection() as connection:
            await _create_registry(connection)
            applied = await _applied(connection)
            files = _migration_files()
            unknown = set(applied) - {version for version, _, _ in files}
            if unknown:
                raise MigrationError(
                    "migrations recorded but not present: " + ", ".join(sorted(unknown))
                )
            for version, sql, checksum in files:
                known = applied.get(version)
                if version in applied:
                    if known is None:
                        async with connection.transaction():
                            await connection.execute(
                                "update schema_migrations set checksum = %s "
                                "where version = %s",
                                (checksum, version),
                            )
                        logger.info("recorded checksum for migration %s", version)
                        continue
                    if known != checksum:
                        raise MigrationError(
                            f"migration {version} changed after it was applied "
                            f"({known[:12]} != {checksum[:12]})"
                        )
                    continue
                logger.info("applying migration %s", version)
                async with connection.transaction():
                    await connection.execute(sql)
                    await connection.execute(
                        "insert into schema_migrations (version, checksum) "
                        "values (%s, %s)",
                        (version, checksum),
                    )

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._pool.close()

    async def __aenter__(self) -> Database:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()


async def _create_registry(connection: AsyncConnection) -> None:
    async with connection.transaction():
        await connection.execute(
            "create table if not exists schema_migrations ("
            "version text primary key, "
            "checksum text, "
            "applied_at timestamptz not null default now())"
        )
        await connection.execute(
            "alter table schema_migrations add column if not exists checksum text"
        )


async def _applied(connection: AsyncConnection) -> dict[str, str | None]:
    async with connection.transaction():
        cursor = await connection.execute(
            "select version, checksum from schema_migrations"
        )
        return {row["version"]: row["checksum"] for row in await cursor.fetchall()}
