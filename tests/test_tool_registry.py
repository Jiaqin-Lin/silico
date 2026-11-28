import asyncio

import pytest
from pydantic import BaseModel

from app.core.tools import ToolContext, ToolFailure, ToolRegistry, tool


class AddArgs(BaseModel):
    a: int
    b: int


def make_add_tool(timeout_s: float = 1.0, max_output_chars: int | None = None):
    @tool(
        AddArgs,
        name="add",
        description="Add two numbers",
        timeout_s=timeout_s,
        max_output_chars=max_output_chars,
    )
    def add(args: AddArgs, ctx: ToolContext) -> dict[str, int]:
        return {"sum": args.a + args.b}

    return add


def test_success_returns_sorted_json() -> None:
    async def scenario() -> None:
        registry = ToolRegistry([make_add_tool()])
        result = await registry.call("add", {"a": 2, "b": 3}, ToolContext())

        assert result.is_error is False
        assert result.content == '{"sum": 5}'
        assert result.details == {"sum": 5}
        assert result.duration_ms >= 0

    asyncio.run(scenario())


def test_async_handler_is_supported() -> None:
    class EchoArgs(BaseModel):
        text: str

    @tool(EchoArgs, name="echo", description="Echo text", timeout_s=1.0)
    async def echo(args: EchoArgs, ctx: ToolContext) -> str:
        await asyncio.sleep(0)
        return args.text

    async def scenario() -> None:
        registry = ToolRegistry([echo])
        result = await registry.call("echo", {"text": "hi"}, ToolContext())

        assert result.is_error is False
        assert result.content == "hi"

    asyncio.run(scenario())


def test_invalid_arguments_are_reported() -> None:
    async def scenario() -> None:
        registry = ToolRegistry([make_add_tool()])
        result = await registry.call("add", {"a": "no", "b": 3}, ToolContext())

        assert result.is_error is True
        assert "invalid arguments" in result.content

    asyncio.run(scenario())


def test_unknown_tool_lists_only_available_tools() -> None:
    async def scenario() -> None:
        registry = ToolRegistry([make_add_tool()])
        result = await registry.call(
            "add",
            {"a": 2, "b": 3},
            ToolContext(),
            available={"other"},
        )

        assert result.is_error is True
        assert "available tools: other" in result.content

    asyncio.run(scenario())


def test_timeout_is_reported() -> None:
    class SlowArgs(BaseModel):
        pass

    @tool(SlowArgs, name="slow", description="Sleep", timeout_s=0.01)
    async def slow(args: SlowArgs, ctx: ToolContext) -> str:
        await asyncio.sleep(10)
        return "never"

    async def scenario() -> None:
        registry = ToolRegistry([slow])
        result = await registry.call("slow", {}, ToolContext())

        assert result.is_error is True
        assert "timed out" in result.content

    asyncio.run(scenario())


def test_value_error_becomes_business_error() -> None:
    class InputArgs(BaseModel):
        value: int

    @tool(InputArgs, name="reject", description="Reject", timeout_s=1.0)
    def reject(args: InputArgs, ctx: ToolContext) -> str:
        raise ValueError("value must be positive")

    async def scenario() -> None:
        registry = ToolRegistry([reject])
        result = await registry.call("reject", {"value": -1}, ToolContext())

        assert result.is_error is True
        assert "value must be positive" in result.content

    asyncio.run(scenario())


def test_unexpected_error_becomes_internal_error() -> None:
    class InputArgs(BaseModel):
        pass

    @tool(InputArgs, name="boom", description="Boom", timeout_s=1.0)
    def boom(args: InputArgs, ctx: ToolContext) -> str:
        raise RuntimeError("boom")

    async def scenario() -> None:
        registry = ToolRegistry([boom])
        result = await registry.call("boom", {}, ToolContext())

        assert result.is_error is True
        assert "RuntimeError: boom" in result.content

    asyncio.run(scenario())


def test_long_output_is_truncated() -> None:
    class OutputArgs(BaseModel):
        pass

    @tool(OutputArgs, name="long", description="Long output", timeout_s=1.0)
    def long_output(args: OutputArgs, ctx: ToolContext) -> str:
        return "0123456789"

    async def scenario() -> None:
        registry = ToolRegistry([long_output], max_output_chars=5)
        result = await registry.call("long", {}, ToolContext())

        assert result.is_error is False
        assert result.content == "01234\n...[truncate 5 chars]"

    asyncio.run(scenario())


def test_a_tool_can_raise_its_output_limit() -> None:
    class OutputArgs(BaseModel):
        pass

    @tool(
        OutputArgs,
        name="long",
        description="Long output",
        timeout_s=1.0,
        max_output_chars=50,
    )
    def long_output(args: OutputArgs, ctx: ToolContext) -> str:
        return "x" * 20

    async def scenario() -> None:
        registry = ToolRegistry([long_output], max_output_chars=5)
        result = await registry.call("long", {}, ToolContext())

        assert result.is_error is False
        assert result.content == "x" * 20

    asyncio.run(scenario())


def test_a_failure_details_stay_visible_in_the_model_text() -> None:
    class InputArgs(BaseModel):
        command: str

    @tool(InputArgs, name="fail", description="Fail", timeout_s=1.0)
    def fail(args: InputArgs, ctx: ToolContext) -> str:
        raise ToolFailure("Command exited with code 3", details={"exit_code": 3})

    async def scenario() -> None:
        registry = ToolRegistry([fail])
        result = await registry.call("fail", {"command": "exit 3"}, ToolContext())

        assert result.is_error is True
        assert result.details == {"exit_code": 3}
        # A failure's structured details must be in the text the model reads,
        # or it cannot act on the same information a caller sees.
        assert f"code {result.details['exit_code']}" in result.content

    asyncio.run(scenario())


def test_duplicate_tool_names_are_rejected() -> None:
    with pytest.raises(ValueError):
        ToolRegistry([make_add_tool(), make_add_tool()])


def test_max_output_chars_must_be_positive() -> None:
    with pytest.raises(ValueError):
        ToolRegistry([], max_output_chars=0)
