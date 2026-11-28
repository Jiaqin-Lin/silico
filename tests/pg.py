"""Helpers for tests that need the real database.

The tests skip when Postgres is not there, so a checkout without the container
still runs. Set `TEST_DATABASE_URL` to point somewhere else.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
import pytest

from app.agent.session import AgentSession
from app.store.db import Database
from app.store.input_postgres import PostgresInputStore
from app.store.lease_postgres import PostgresLeaseStore
from app.store.session_postgres import PostgresSessionStore

TEST_DSN = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://dev:dev@127.0.0.1:5432/reuben_agent_test",
)


@asynccontextmanager
async def postgres() -> AsyncIterator[Database]:
    """An open database with empty tables, or skip."""
    if not await reachable():
        pytest.skip(f"no Postgres at {TEST_DSN}")

    database = await Database.open(TEST_DSN)
    try:
        await truncate(database)
        yield database
    finally:
        await database.close()


async def truncate(database: Database) -> None:
    async with database.transaction() as connection:
        await connection.execute(
            "truncate table session cascade; "
            "truncate table run_event; "
            "truncate table run"
        )


async def empty_database() -> None:
    """Skip when Postgres is unreachable, then leave the tables empty."""
    async with postgres():
        pass


async def reachable() -> bool:
    try:
        connection = await asyncio.wait_for(
            psycopg.AsyncConnection.connect(TEST_DSN, connect_timeout=2),
            timeout=3,
        )
    except (OSError, psycopg.Error, TimeoutError):
        return False
    await connection.close()
    return True


def postgres_session(
    database: Database,
    store: PostgresSessionStore,
    stream_fn: object,
    *,
    tools: object,
    events: object,
    **options: object,
) -> AgentSession:
    """A session whose lease, queue and transcript all live in the database."""
    return AgentSession(
        store=store,
        leases=PostgresLeaseStore(database),
        inputs=PostgresInputStore(database),
        stream_fn=stream_fn,  # type: ignore[arg-type]
        tools=tools,  # type: ignore[arg-type]
        events=events,  # type: ignore[arg-type]
        **options,  # type: ignore[arg-type]
    )
