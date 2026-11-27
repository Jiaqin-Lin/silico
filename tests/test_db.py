"""连接与事务的入口：Database.transaction。

store 的行为在别的文件里测；这里只确认边界本身——成功提交、异常回滚、
只读事务真的只读。
"""

from __future__ import annotations

import asyncio

import psycopg
import pytest

from app.infra.db import Database
from tests.pg import TEST_DSN, postgres, reachable


def test_transaction_commits_on_success() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            async with database.transaction() as tx:
                await tx.execute(
                    "insert into session (id, agent) values (%s, %s)",
                    ("s1", "tester"),
                )

            async with database.transaction(readonly=True) as tx:
                row = await (
                    await tx.execute("select agent from session where id = 's1'")
                ).fetchone()
            assert row == {"agent": "tester"}

    asyncio.run(scenario())


def test_transaction_rolls_back_on_error() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            with pytest.raises(RuntimeError):
                async with database.transaction() as tx:
                    await tx.execute(
                        "insert into session (id, agent) values (%s, %s)",
                        ("s1", "tester"),
                    )
                    raise RuntimeError("give up")

            async with database.transaction(readonly=True) as tx:
                count = await (
                    await tx.execute("select count(*) as n from session")
                ).fetchone()
            assert count == {"n": 0}

    asyncio.run(scenario())


def test_readonly_transaction_refuses_writes() -> None:
    async def scenario() -> None:
        async with postgres() as database:
            with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
                async with database.transaction(readonly=True) as tx:
                    await tx.execute(
                        "insert into session (id, agent) values (%s, %s)",
                        ("s1", "tester"),
                    )

    asyncio.run(scenario())


def test_close_is_idempotent() -> None:
    async def scenario() -> None:
        if not await reachable():
            pytest.skip(f"no Postgres at {TEST_DSN}")
        database = await Database.open(TEST_DSN)
        await database.close()
        await database.close()

    asyncio.run(scenario())
