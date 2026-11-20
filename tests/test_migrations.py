from __future__ import annotations

import asyncio
from importlib import resources

from app.infra.db import Database
from tests.pg import postgres


def migration_names() -> list[str]:
    root = resources.files("app.infra").joinpath("migrations")
    return sorted(
        item.name.removesuffix(".sql")
        for item in root.iterdir()
        if item.name.endswith(".sql")
    )


async def versions(database: Database) -> list[str]:
    async with database.connection() as connection:
        cursor = await connection.execute(
            "select version from schema_migrations order by version"
        )
        return [row["version"] for row in await cursor.fetchall()]


def test_every_migration_is_recorded_and_running_again_is_a_no_op() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            assert await versions(database) == migration_names()

            await database.migrate()
            assert await versions(database) == migration_names()

            async with database.connection() as connection:
                columns = await (
                    await connection.execute(
                        "select column_name from information_schema.columns "
                        "where table_schema = current_schema() "
                        "and table_name = 'session'"
                    )
                ).fetchall()
                column_names = {row["column_name"] for row in columns}
                assert "parent_session_id" not in column_names
                assert "title" not in column_names

                indexes = await (
                    await connection.execute(
                        "select indexname, indexdef from pg_indexes "
                        "where schemaname = current_schema()"
                    )
                ).fetchall()
                by_name = {row["indexname"]: row["indexdef"] for row in indexes}
                assert "entry_payload_idx" not in by_name
                assert "run_event_type_idx" not in by_name
                assert "unique" in by_name["run_event_run_idx"].lower()

    asyncio.run(scenario())
