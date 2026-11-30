"""Run tool calls: validate arguments, apply hooks, repair results, emit events.

Tool results are always produced, even for calls that never ran. A model that
issued a broken call gets one result per call, in the order it wrote them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from .events import (
    AgentEventSink,
    MessageEnd,
    MessageStart,
    ToolExecutionEnd,
    ToolExecutionStart,
)
from .messages import (
    AssistantMessage,
    Content,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    content_text,
)
from .tools.registry import Tool, ToolContext, ToolFailure, ToolOutput, ToolResult

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ToolCallContext:
    assistant_message: AssistantMessage
    tool_call: ToolCallContent
    arguments: BaseModel
    context: Any


@dataclass(frozen=True, slots=True)
class ToolCallDecision:
    block: bool = False
    reason: str | None = None


class _Unset:
    def __repr__(self) -> str:
        return "UNSET"


UNSET: Any = _Unset()


@dataclass(frozen=True, slots=True)
class ToolResultContext:
    assistant_message: AssistantMessage
    tool_call: ToolCallContent
    arguments: BaseModel
    result: ToolResult
    is_error: bool
    context: Any


@dataclass(frozen=True, slots=True)
class ToolResultOverride:
    content: Content | None = UNSET
    details: Any = UNSET
    is_error: bool | None = UNSET


@dataclass(frozen=True, slots=True)
class ToolBatch:
    messages: list[ToolResultMessage]


BeforeToolCall = Callable[[ToolCallContext], Awaitable[ToolCallDecision | None]]
AfterToolCall = Callable[[ToolResultContext], Awaitable[ToolResultOverride | None]]


async def execute_tool_calls(
    context: Any,
    assistant_message: AssistantMessage,
    *,
    before_tool_call: BeforeToolCall | None,
    after_tool_call: AfterToolCall | None,
    tool_context: ToolContext | None = None,
    emit: AgentEventSink,
) -> ToolBatch:
    results: list[ToolResultMessage] = []

    for call in assistant_message.tool_calls:
        await emit(
            ToolExecutionStart(
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
            )
        )
        executed = await execute_one(
            call,
            context=context,
            assistant_message=assistant_message,
            before_tool_call=before_tool_call,
            after_tool_call=after_tool_call,
            tool_context=tool_context or ToolContext(),
        )
        await emit(
            ToolExecutionEnd(
                tool_call_id=call.id,
                tool_name=call.name,
                content=content_text(executed.content),
                details=executed.details,
                is_error=executed.is_error,
                duration_ms=executed.duration_ms,
            )
        )

        message = ToolResultMessage(
            tool_call_id=call.id,
            tool_name=call.name,
            content=executed.content,
            is_error=executed.is_error,
            details=_json_safe(executed.details),
            duration_ms=executed.duration_ms,
        )
        results.append(message)
        await emit(MessageStart(message=message))
        await emit(MessageEnd(message=message))

    return ToolBatch(messages=results)


async def execute_one(
    call: ToolCallContent,
    *,
    context: Any,
    assistant_message: AssistantMessage,
    before_tool_call: BeforeToolCall | None,
    after_tool_call: AfterToolCall | None,
    tool_context: ToolContext | None = None,
) -> ToolResult:
    if call.arguments_error:
        return ToolResult(
            content=_text(
                f"tool call '{call.name}' has invalid arguments: {call.arguments_error}"
            ),
            is_error=True,
        )

    tool = next((item for item in context.tools if item.name == call.name), None)
    if tool is None:
        return _unknown_tool(call.name, [item.name for item in context.tools])

    try:
        arguments = tool.args_model.model_validate(call.arguments)
    except ValidationError as exc:
        return ToolResult(
            content=_text(_invalid_arguments(call.name, exc)),
            is_error=True,
        )

    if before_tool_call is not None:
        decision = await before_tool_call(
            ToolCallContext(
                assistant_message=assistant_message,
                tool_call=call,
                arguments=arguments,
                context=context,
            )
        )
        if decision is not None and decision.block:
            return ToolResult(
                content=_text(decision.reason or "tool execution was blocked"),
                is_error=True,
            )

    result = await _run_tool(tool, arguments, tool_context or ToolContext())

    if after_tool_call is not None:
        override = await after_tool_call(
            ToolResultContext(
                assistant_message=assistant_message,
                tool_call=call,
                arguments=arguments,
                result=result,
                is_error=result.is_error,
                context=context,
            )
        )
        if override is not None:
            result = ToolResult(
                content=(
                    result.content
                    if override.content is UNSET or override.content is None
                    else override.content
                ),
                details=(
                    result.details if override.details is UNSET else override.details
                ),
                is_error=(
                    result.is_error
                    if override.is_error is UNSET or override.is_error is None
                    else override.is_error
                ),
                duration_ms=result.duration_ms,
            )

    return result


async def fail_tool_calls_from_truncated_message(
    tool_calls: Sequence[ToolCallContent], *, emit: AgentEventSink
) -> ToolBatch:
    """Report every call of a truncated message as failed instead of running it."""
    results: list[ToolResultMessage] = []

    for call in tool_calls:
        await emit(
            ToolExecutionStart(
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
            )
        )
        result = ToolResult(
            content=_text(
                f"tool call '{call.name}' was not executed: the response hit the "
                "output token limit, so its arguments may be truncated. Re-issue "
                "the tool call with complete arguments."
            ),
            is_error=True,
        )
        await emit(
            ToolExecutionEnd(
                tool_call_id=call.id,
                tool_name=call.name,
                content=content_text(result.content),
                is_error=True,
            )
        )
        message = ToolResultMessage(
            tool_call_id=call.id,
            tool_name=call.name,
            content=result.content,
            is_error=True,
        )
        results.append(message)
        await emit(MessageStart(message=message))
        await emit(MessageEnd(message=message))

    return ToolBatch(messages=results)


def complete_tool_rounds(messages: Sequence[Message]) -> list[Message]:
    """Drop half rounds, orphan results, and repeated results from one call."""
    answered = {
        message.tool_call_id
        for message in messages
        if isinstance(message, ToolResultMessage)
    }
    declared = {
        call.id
        for message in messages
        if isinstance(message, AssistantMessage)
        for call in message.tool_calls
    }
    dropped: set[str] = set()
    for message in messages:
        if isinstance(message, AssistantMessage) and message.tool_calls:
            calls = {call.id for call in message.tool_calls}
            if not calls <= answered:
                dropped |= calls

    kept: list[Message] = []
    answered_once: set[str] = set()
    for message in messages:
        if isinstance(message, AssistantMessage) and message.tool_calls:
            calls = {call.id for call in message.tool_calls}
            if not calls <= answered:
                continue
        if isinstance(message, ToolResultMessage):
            identifier = message.tool_call_id
            if (
                identifier in dropped
                or identifier not in declared
                or identifier in answered_once
            ):
                continue
            answered_once.add(identifier)
        kept.append(message)
    return kept


async def _run_tool(
    tool: Tool,
    arguments: BaseModel,
    context: ToolContext,
) -> ToolResult:
    started = time.perf_counter()

    def elapsed_ms() -> float:
        return (time.perf_counter() - started) * 1000

    try:
        output = await asyncio.wait_for(
            tool.run(arguments, context), timeout=tool.timeout_s
        )
    except TimeoutError:
        if tool.is_async:
            detail = "the async handler was cancelled at its next await"
        else:
            detail = "the sync handler runs in a worker thread and cannot be stopped"
        return ToolResult(
            content=_text(
                f"tool '{tool.name}' timed out after {tool.timeout_s}s: {detail}"
            ),
            is_error=True,
            duration_ms=elapsed_ms(),
        )
    except ToolFailure as exc:
        return ToolResult(
            content=_text(exc.content),
            is_error=True,
            details=exc.details,
            duration_ms=elapsed_ms(),
        )
    except ValueError as exc:
        logger.info("tool '%s' rejected the inputs: %s", tool.name, exc)
        return ToolResult(
            content=_text(f"tool '{tool.name}' rejected the inputs: {exc}"),
            is_error=True,
            duration_ms=elapsed_ms(),
        )
    except Exception as exc:
        logger.exception("tool '%s' raised", tool.name)
        return ToolResult(
            content=_text(f"tool '{tool.name}' failed: {type(exc).__name__}: {exc}"),
            is_error=True,
            duration_ms=elapsed_ms(),
        )

    if isinstance(output, ToolOutput):
        return ToolResult(
            content=list(output.content),
            details=output.details,
            duration_ms=elapsed_ms(),
        )

    if isinstance(output, str):
        content = output
    else:
        try:
            content = json.dumps(output, ensure_ascii=False, default=str)
        except Exception as exc:
            logger.exception("tool '%s' returned unserializable output", tool.name)
            return ToolResult(
                content=_text(
                    f"tool '{tool.name}' returned unserializable output: "
                    f"{type(exc).__name__}: {exc}"
                ),
                is_error=True,
                duration_ms=elapsed_ms(),
            )

    return ToolResult(content=_text(content), details=output, duration_ms=elapsed_ms())


def _text(message: str) -> Content:
    """A tool's own words, as the blocks every message carries."""
    return [TextContent(text=message)]


def _unknown_tool(name: str, available: Iterable[str]) -> ToolResult:
    names = sorted(available)
    detail = (
        f"available tools: {', '.join(names)}" if names else "no tools are available"
    )
    return ToolResult(content=_text(f"unknown tool '{name}', {detail}"), is_error=True)


def _invalid_arguments(name: str, error: ValidationError) -> str:
    errors = error.errors(include_url=False)
    return (
        f"invalid arguments for '{name}': "
        f"{json.dumps(errors, ensure_ascii=False, default=str)}"
    )


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


__all__ = [
    "AfterToolCall",
    "BeforeToolCall",
    "ToolBatch",
    "ToolCallContext",
    "ToolCallDecision",
    "ToolResultContext",
    "ToolResultOverride",
    "complete_tool_rounds",
    "execute_one",
    "execute_tool_calls",
    "fail_tool_calls_from_truncated_message",
]
