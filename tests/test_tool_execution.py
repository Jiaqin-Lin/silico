"""Tool call execution: order, failures that never ran, and half-round repair."""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.agent_loop import AgentContext
from app.core.events import AgentEvent
from app.core.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.core.tool_execution import (
    ToolCallDecision,
    ToolResultOverride,
    complete_tool_rounds,
    execute_one,
    execute_tool,
    execute_tool_calls,
    fail_tool_calls_from_truncated_message,
)
from app.core.tools import ToolContext
from tests.fakes import assistant, make_tools


class Sink:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    async def __call__(self, event: AgentEvent) -> None:
        self.events.append(event)


async def run_calls(
    message: AssistantMessage,
    *,
    tools: list | None = None,
    **hooks: Any,  # type: ignore[type-arg]
) -> tuple[list[ToolResultMessage], Sink]:
    sink = Sink()
    batch = await execute_tool_calls(
        AgentContext(tools=list(tools or []), messages=[message]),
        message,
        before_tool_call=hooks.get("before_tool_call"),
        after_tool_call=hooks.get("after_tool_call"),
        emit=sink,
    )
    return batch.messages, sink


def test_results_come_back_in_the_order_the_calls_were_written() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
            ToolCallContent(id="c2", name="other", arguments={"text": "b"}),
            stop_reason="tool_use",
        )

        results, sink = await run_calls(message, tools=make_tools(recorder))

        assert [(result.tool_call_id, result.content) for result in results] == [
            ("c1", "echo: a"),
            ("c2", "other"),
        ]
        assert recorder == [
            {"tool": "echo", "text": "a"},
            {"tool": "other", "text": "b"},
        ]
        assert [
            (event.type, getattr(event, "tool_call_id", None)) for event in sink.events
        ] == [
            ("tool_execution_start", "c1"),
            ("tool_execution_end", "c1"),
            ("message_start", None),
            ("message_end", None),
            ("tool_execution_start", "c2"),
            ("tool_execution_end", "c2"),
            ("message_start", None),
            ("message_end", None),
        ]

    asyncio.run(scenario())


def test_invalid_arguments_are_reported_without_running_the_tool() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(id="c1", name="echo", arguments={}),
            stop_reason="tool_use",
        )

        results, _ = await run_calls(message, tools=make_tools(recorder))

        assert recorder == []
        assert results[0].is_error is True
        assert results[0].tool_call_id == "c1"
        assert "invalid arguments for 'echo'" in results[0].content

    asyncio.run(scenario())


def test_unparsable_arguments_never_reach_the_tool() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(
                id="c1", name="echo", arguments={}, arguments_error="unexpected end"
            ),
            stop_reason="tool_use",
        )

        results, _ = await run_calls(message, tools=make_tools(recorder))

        assert recorder == []
        assert results[0].is_error is True
        assert "unexpected end" in results[0].content

    asyncio.run(scenario())


def test_an_unknown_tool_fails_with_the_available_names() -> None:
    async def scenario() -> None:
        message = assistant(
            ToolCallContent(id="c1", name="nope", arguments={}),
            stop_reason="tool_use",
        )

        results, _ = await run_calls(message, tools=make_tools([]))

        assert results[0].is_error is True
        assert "unknown tool 'nope'" in results[0].content
        assert "echo" in results[0].content

    asyncio.run(scenario())


def test_a_truncated_message_fails_every_call_without_running_any() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
            ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
            stop_reason="length",
        )
        sink = Sink()

        batch = await fail_tool_calls_from_truncated_message(
            message.tool_calls, emit=sink
        )

        assert recorder == []
        assert [result.tool_call_id for result in batch.messages] == ["c1", "c2"]
        assert all(result.is_error for result in batch.messages)
        assert "output token limit" in batch.messages[0].content
        assert [event.type for event in sink.events].count("tool_execution_end") == 2

    asyncio.run(scenario())


def test_the_before_hook_can_block_a_call() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
            stop_reason="tool_use",
        )

        async def before(context: Any) -> ToolCallDecision:
            return ToolCallDecision(block=True, reason="not in this directory")

        results, _ = await run_calls(
            message, tools=make_tools(recorder), before_tool_call=before
        )

        assert recorder == []
        assert results[0].is_error is True
        assert results[0].content == "not in this directory"

    asyncio.run(scenario())


def test_the_after_hook_can_replace_the_result() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        message = assistant(
            ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
            stop_reason="tool_use",
        )

        async def after(context: Any) -> ToolResultOverride:
            return ToolResultOverride(
                content="replaced", details={"replaced": True}, is_error=True
            )

        results, _ = await run_calls(
            message, tools=make_tools(recorder), after_tool_call=after
        )

        assert recorder == [{"tool": "echo", "text": "a"}]
        assert results[0].content == "replaced"
        assert results[0].details == {"replaced": True}
        assert results[0].is_error is True

    asyncio.run(scenario())


def test_execute_one_runs_a_single_call_for_a_caller_without_a_loop() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        call = ToolCallContent(id="c1", name="echo", arguments={"text": "hi"})

        result = await execute_one(
            call,
            context=AgentContext(tools=make_tools(recorder)),
            assistant_message=assistant(call, stop_reason="tool_use"),
            before_tool_call=None,
            after_tool_call=None,
        )

        assert result.content == "echo: hi"
        assert result.is_error is False

    asyncio.run(scenario())


def test_execute_tool_honours_the_available_set() -> None:
    async def scenario() -> None:
        recorder: list[dict[str, Any]] = []
        tools = make_tools(recorder)

        result = await execute_tool(
            "other",
            {"text": "x"},
            tools=tools,
            tool_context=ToolContext(),
            available=["echo"],
        )

        assert result.is_error is True
        assert "unknown tool 'other'" in result.content
        assert recorder == []

    asyncio.run(scenario())


def test_a_round_with_one_missing_result_is_dropped_whole() -> None:
    message = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
        stop_reason="tool_use",
    )
    kept = complete_tool_rounds(
        [
            UserMessage(content="go"),
            message,
            ToolResultMessage(tool_call_id="c1", tool_name="echo", content="a"),
        ]
    )

    assert [item.role for item in kept] == ["user"]


def test_a_complete_round_survives_repair() -> None:
    message = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        stop_reason="tool_use",
    )
    result = ToolResultMessage(tool_call_id="c1", tool_name="echo", content="a")

    kept = complete_tool_rounds(
        [UserMessage(content="go"), message, result, assistant(TextContent(text="ok"))]
    )

    assert [item.role for item in kept] == [
        "user",
        "assistant",
        "toolResult",
        "assistant",
    ]


def test_a_plain_message_is_never_touched_by_repair() -> None:
    messages = [
        UserMessage(content="a"),
        assistant(TextContent(text="b")),
        UserMessage(content="c"),
    ]

    assert complete_tool_rounds(messages) == messages
