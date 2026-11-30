"""Tool call execution: order, failures that never ran, and half-round repair."""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from app.core.agent_loop import AgentContext
from app.core.events import AgentEvent
from app.core.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
)
from app.core.tool_execution import (
    ToolCallDecision,
    ToolResultOverride,
    complete_tool_rounds,
    execute_one,
    execute_tool_calls,
    fail_tool_calls_from_truncated_message,
)
from app.core.tools import Tool, ToolContext, ToolFailure, ToolResult, tool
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

        assert [
            (result.tool_call_id, content_text(result.content)) for result in results
        ] == [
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
        assert "invalid arguments for 'echo'" in content_text(results[0].content)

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
        assert "unexpected end" in content_text(results[0].content)

    asyncio.run(scenario())


def test_an_unknown_tool_fails_with_the_available_names() -> None:
    async def scenario() -> None:
        message = assistant(
            ToolCallContent(id="c1", name="nope", arguments={}),
            stop_reason="tool_use",
        )

        results, _ = await run_calls(message, tools=make_tools([]))

        assert results[0].is_error is True
        assert "unknown tool 'nope'" in content_text(results[0].content)
        assert "echo" in content_text(results[0].content)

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
        assert "output token limit" in content_text(batch.messages[0].content)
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
        assert content_text(results[0].content) == "not in this directory"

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
                content=[TextContent(text="replaced")],
                details={"replaced": True},
                is_error=True,
            )

        results, _ = await run_calls(
            message, tools=make_tools(recorder), after_tool_call=after
        )

        assert recorder == [{"tool": "echo", "text": "a"}]
        assert content_text(results[0].content) == "replaced"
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

        assert content_text(result.content) == "echo: hi"
        assert result.is_error is False

    asyncio.run(scenario())


async def run_one(tool_item: Tool, arguments: dict[str, Any]) -> ToolResult:
    call = ToolCallContent(id="c1", name=tool_item.name, arguments=arguments)
    return await execute_one(
        call,
        context=AgentContext(tools=[tool_item]),
        assistant_message=assistant(call, stop_reason="tool_use"),
        before_tool_call=None,
        after_tool_call=None,
    )


class JsonArgs(BaseModel):
    pass


@tool(JsonArgs, name="sum", description="Return a dict", timeout_s=1.0)
def sum_tool(args: JsonArgs, ctx: ToolContext) -> dict[str, int]:
    return {"sum": 5}


class TextArgs(BaseModel):
    text: str


@tool(TextArgs, name="echo", description="Echo text", timeout_s=1.0)
async def echo_tool(args: TextArgs, ctx: ToolContext) -> str:
    await asyncio.sleep(0)
    return args.text


@tool(JsonArgs, name="slow", description="Sleep", timeout_s=0.01)
async def slow_tool(args: JsonArgs, ctx: ToolContext) -> str:
    await asyncio.sleep(10)
    return "never"


@tool(JsonArgs, name="boom", description="Boom", timeout_s=1.0)
def boom_tool(args: JsonArgs, ctx: ToolContext) -> str:
    raise RuntimeError("boom")


class ValueArgs(BaseModel):
    value: int


@tool(ValueArgs, name="reject", description="Reject", timeout_s=1.0)
def reject_tool(args: ValueArgs, ctx: ToolContext) -> str:
    raise ValueError("value must be positive")


@tool(TextArgs, name="fail", description="Fail", timeout_s=1.0)
def fail_tool(args: TextArgs, ctx: ToolContext) -> str:
    raise ToolFailure("Command exited with code 3", details={"exit_code": 3})


def test_a_dict_result_becomes_json_for_the_model_and_stays_bare_in_details() -> None:
    async def scenario() -> None:
        result = await run_one(sum_tool, {})

        assert result.is_error is False
        assert content_text(result.content) == '{"sum": 5}'
        assert result.details == {"sum": 5}
        assert result.duration_ms >= 0

    asyncio.run(scenario())


def test_an_async_handler_is_awaited() -> None:
    async def scenario() -> None:
        result = await run_one(echo_tool, {"text": "hi"})

        assert result.is_error is False
        assert content_text(result.content) == "hi"

    asyncio.run(scenario())


def test_a_timeout_is_reported_as_a_failed_result() -> None:
    async def scenario() -> None:
        result = await run_one(slow_tool, {})

        assert result.is_error is True
        assert "timed out" in content_text(result.content)

    asyncio.run(scenario())


def test_a_value_error_becomes_a_business_error() -> None:
    async def scenario() -> None:
        result = await run_one(reject_tool, {"value": -1})

        assert result.is_error is True
        assert "value must be positive" in content_text(result.content)

    asyncio.run(scenario())


def test_an_unexpected_exception_names_its_type() -> None:
    async def scenario() -> None:
        result = await run_one(boom_tool, {})

        assert result.is_error is True
        assert "RuntimeError: boom" in content_text(result.content)

    asyncio.run(scenario())


def test_a_failure_details_stay_visible_in_the_model_text() -> None:
    async def scenario() -> None:
        result = await run_one(fail_tool, {"text": "x"})

        assert result.is_error is True
        assert result.details == {"exit_code": 3}
        # A failure's structured details must be in the text the model reads,
        # or it cannot act on the same information a caller sees.
        assert f"code {result.details['exit_code']}" in content_text(result.content)

    asyncio.run(scenario())


def test_a_round_with_one_missing_result_is_dropped_whole() -> None:
    message = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
        stop_reason="tool_use",
    )
    kept = complete_tool_rounds(
        [
            UserMessage(content=[TextContent(text="go")]),
            message,
            ToolResultMessage(
                tool_call_id="c1", tool_name="echo", content=[TextContent(text="a")]
            ),
        ]
    )

    assert [item.role for item in kept] == ["user"]


def test_a_result_without_its_call_is_dropped() -> None:
    kept = complete_tool_rounds(
        [
            UserMessage(content=[TextContent(text="go")]),
            ToolResultMessage(
                tool_call_id="c1", tool_name="echo", content=[TextContent(text="a")]
            ),
        ]
    )

    assert [item.role for item in kept] == ["user"]


def test_a_repeated_result_keeps_the_first_one() -> None:
    message = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        stop_reason="tool_use",
    )
    kept = complete_tool_rounds(
        [
            UserMessage(content=[TextContent(text="go")]),
            message,
            ToolResultMessage(
                tool_call_id="c1", tool_name="echo", content=[TextContent(text="first")]
            ),
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="echo",
                content=[TextContent(text="second")],
            ),
        ]
    )

    assert [
        content_text(item.content)
        for item in kept
        if isinstance(item, ToolResultMessage)
    ] == ["first"]


def test_a_complete_round_survives_repair() -> None:
    message = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        stop_reason="tool_use",
    )
    result = ToolResultMessage(
        tool_call_id="c1", tool_name="echo", content=[TextContent(text="a")]
    )

    kept = complete_tool_rounds(
        [
            UserMessage(content=[TextContent(text="go")]),
            message,
            result,
            assistant(TextContent(text="ok")),
        ]
    )

    assert [item.role for item in kept] == [
        "user",
        "assistant",
        "toolResult",
        "assistant",
    ]


def test_a_plain_message_is_never_touched_by_repair() -> None:
    messages = [
        UserMessage(content=[TextContent(text="a")]),
        assistant(TextContent(text="b")),
        UserMessage(content=[TextContent(text="c")]),
    ]

    assert complete_tool_rounds(messages) == messages
