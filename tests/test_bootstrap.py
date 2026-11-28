"""The composition root builds something that really runs.

The model is scripted and the tools are the test doubles, but the database is
real: the point is that `build_runtime` wires the same store, bus, and sink the
rest of the suite checks one at a time.
"""

from __future__ import annotations

import asyncio

from app.bootstrap import Runtime, build_runtime
from app.core.messages import Delta, TextContent
from app.store import events_postgres as mapper
from tests.fakes import (
    StreamingFakeLLM,
    assistant,
    make_config,
    make_registry,
)
from tests.pg import TEST_DSN, empty_database


async def event_types(runtime: Runtime, run_id: str) -> list[str]:
    async with runtime.database.transaction(readonly=True) as connection:
        return [event.type for event in await mapper.select_run(connection, run_id)]


def test_a_runtime_answers_and_writes_both_records() -> None:
    async def scenario() -> None:
        # Skips when Postgres is absent and starts from empty tables.
        await empty_database()

        runtime = await build_runtime(
            database_url=TEST_DSN,
            llm=StreamingFakeLLM(
                [assistant(TextContent(text="hello back"))],
                [Delta(kind="text", text="hello "), Delta(kind="text", text="back")],
            ),
            tools=make_registry([]),
        )
        # Nothing was left running before this process started.
        assert runtime.recovered == []

        try:
            result = await runtime.session.say(
                session_id="boot1",
                text="hello",
                config=make_config(),
            )
            await runtime.sink.flush()

            assert result.output == "hello back"
            assert [entry.kind for entry in await runtime.store.path("boot1")] == [
                "user",
                "assistant",
            ]
            types = await event_types(runtime, result.run_id)
            assert types[0] == "run_started"
            assert types[-1] == "run_finished"
            assert "message_delta" not in types
            assert types.count("message_end") == 2
        finally:
            await runtime.close()

    asyncio.run(scenario())
