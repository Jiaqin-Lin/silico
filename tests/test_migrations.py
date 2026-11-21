from __future__ import annotations

import asyncio
import re
from importlib import resources
from typing import get_args

import psycopg
import pytest

from app.infra.db import Database, MigrationError, _migration_files
from app.infra.events import EventType, RunStatus
from app.infra.session import EntryKind
from tests.pg import postgres


def migration_names() -> list[str]:
    root = resources.files("app.infra").joinpath("migrations")
    return sorted(
        item.name.removesuffix(".sql")
        for item in root.iterdir()
        if item.name.endswith(".sql")
    )


async def versions(database: Database) -> list[str]:
    async with database.transaction(readonly=True) as connection:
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

            async with database.transaction(readonly=True) as connection:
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


def checksum_of(version: str) -> str:
    return next(
        checksum
        for name, _sql, checksum in _migration_files()
        if name == version
    )


def test_a_changed_migration_is_refused() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction() as connection:
                await connection.execute(
                    "update schema_migrations set checksum = 'changed' "
                    "where version = '0001_initial'"
                )
            try:
                with pytest.raises(MigrationError):
                    await database.migrate()
            finally:
                async with database.transaction() as connection:
                    await connection.execute(
                        "update schema_migrations set checksum = %s "
                        "where version = '0001_initial'",
                        (checksum_of("0001_initial"),),
                    )

    asyncio.run(scenario())


def test_every_migration_has_a_checksum() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction(readonly=True) as connection:
                rows = await (
                    await connection.execute(
                        "select version, checksum from schema_migrations "
                        "order by version"
                    )
                ).fetchall()
            assert [row["version"] for row in rows] == migration_names()
            assert all(row["checksum"] for row in rows)

    asyncio.run(scenario())


def test_a_parent_from_another_session_is_refused() -> None:
    async def scenario() -> None:
        async with postgres() as database, database.transaction() as connection:
            await connection.execute(
                "insert into session (id, agent) values ('s1', 't'), ('s2', 't')"
            )
            await connection.execute(
                "insert into entry (id, session_id, parent_id, kind, payload, "
                "created_at) values ('u1', 's1', null, 'user', '{}'::jsonb, now())"
            )
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                await connection.execute(
                    "insert into entry (id, session_id, parent_id, kind, payload, "
                    "created_at) values ('x', 's2', 'u1', 'user', "
                    "'{}'::jsonb, now())"
                )

    asyncio.run(scenario())


def test_a_dangling_current_entry_is_refused() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction() as connection:
                await connection.execute(
                    "insert into session (id, agent) values ('s1', 't')"
                )
            with pytest.raises(psycopg.errors.ForeignKeyViolation):
                async with database.transaction() as connection:
                    await connection.execute(
                        "update session set current_entry_id = 'ghost' "
                        "where id = 's1'"
                    )

    asyncio.run(scenario())


def test_unknown_kinds_and_event_types_are_refused() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction() as connection:
                await connection.execute(
                    "insert into session (id, agent) values ('s1', 't')"
                )
            with pytest.raises(psycopg.errors.CheckViolation):
                async with database.transaction() as connection:
                    await connection.execute(
                        "insert into entry (id, session_id, parent_id, kind, payload, "
                        "created_at) values ('u1', 's1', null, 'robot', "
                        "'{}'::jsonb, now())"
                    )
            with pytest.raises(psycopg.errors.CheckViolation):
                async with database.transaction() as connection:
                    await connection.execute(
                        "insert into run_event (id, session_id, run_id, seq, type, "
                        "payload, created_at) values ('e1', 's1', 'r1', 1, 'nope', "
                        "'{}'::jsonb, now())"
                    )

    asyncio.run(scenario())


def test_python_and_database_enums_agree() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction(readonly=True) as connection:
                rows = await (
                    await connection.execute(
                        "select conname, pg_get_constraintdef(oid) as definition "
                        "from pg_constraint "
                        "where conname in ('run_event_type_check', "
                        "'entry_kind_check', 'run_status_check')"
                    )
                ).fetchall()
            definitions = {
                row["conname"]: {
                    match for match in re.findall(r"'([^']+)'", row["definition"])
                }
                for row in rows
            }
            assert set(get_args(EventType)) <= definitions["run_event_type_check"]
            assert set(get_args(EntryKind)) <= definitions["entry_kind_check"]
            assert set(get_args(RunStatus)) <= definitions["run_status_check"]

    asyncio.run(scenario())
