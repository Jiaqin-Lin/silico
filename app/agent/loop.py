"""The agent loop: ask the model, run its tools, repeat until it stops.

One run is:
    run_started
    turn_start -> message_start -> message_delta* -> message_end
               -> tool_started / tool_finished (+ the tool result message)
               -> turn_end
    ...
    run_finished | run_failed | run_cancelled

Tools run one at a time. That is deliberate: parallel calls make ordering,
cancellation, and partial failures harder to reason about, and there is no
measurable need for it yet.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Literal

from app.infra.events import EventBus
from app.infra.llm import (
    AssistantMessage,
    Delta,
    LLMClient,
    Message,
    SystemMessage,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.infra.store import MessageStore
from app.infra.tools import ToolContext, ToolResult, ToolRegistry

from .profile import AgentProfile

RunStopReason = Literal["completed", "max_steps", "error"]


@dataclass(slots=True)
class RunResult:
    """Outcome of one run.

    `output` is the text of the last assistant message.
    `messages` only contains messages produced by this run, not prior history.
    Errors are returned here (with `stop_reason="error"`); cancellation is the
    only path that raises.
    """

    agent: str
    session_id: str
    output: str
    steps: int
    usage: Usage
    stop_reason: RunStopReason
    duration_ms: float
    messages: list[Message]
    error_message: str | None = None


class AgentLoop:
    def __init__(
        self,
        *,
        llm: LLMClient,
        tools: ToolRegistry,
        events: EventBus,
        store: MessageStore,
    ) -> None:
        self._llm = llm
        self._tools = tools
        self._events = events
        self._store = store

    async def run(
        self,
        *,
        session_id: str,
        user_input: str,
        profile: AgentProfile,
    ) -> RunResult:
        started = time.perf_counter()
        tool_context = ToolContext(session_id=session_id)

        selected_tools = self._tools.select(profile.tools)
        available = {tool.name for tool in selected_tools}
        tool_specs = self._tools.specs(profile.tools)

        # The profile owns the system prompt, so stored system messages from an
        # older profile are dropped instead of stacking up.
        history = [
            message
            for message in await self._store.load(session_id)
            if not isinstance(message, SystemMessage)
        ]

        user_message = UserMessage(content=user_input)
        messages: list[Message] = [
            SystemMessage(content=profile.system_prompt),
            *history,
            user_message,
        ]
        new_messages: list[Message] = [user_message]

        await self._events.emit(
            "run_started",
            session_id,
            agent=profile.name,
            input=user_input,
        )
        await self._emit_message("message_start", session_id, user_message)
        await self._emit_message("message_end", session_id, user_message)
        await self._store.append(session_id, [user_message])

        steps = 0
        output = ""
        usage = Usage()

        def elapsed_ms() -> float:
            return (time.perf_counter() - started) * 1000

        def result(
            stop_reason: RunStopReason, error_message: str | None = None
        ) -> RunResult:
            return RunResult(
                agent=profile.name,
                session_id=session_id,
                output=output,
                steps=steps,
                usage=usage,
                stop_reason=stop_reason,
                duration_ms=elapsed_ms(),
                messages=new_messages,
                error_message=error_message,
            )

        try:
            while steps < profile.max_steps:
                steps += 1
                await self._events.emit("turn_start", session_id, step=steps)

                # Opened before the request so deltas have something to land in.
                # message_end carries the finished message; this one is empty.
                await self._emit_message(
                    "message_start",
                    session_id,
                    AssistantMessage(model=profile.model or ""),
                )

                reply = await self._ask(
                    session_id=session_id,
                    messages=messages,
                    tool_specs=tool_specs,
                    profile=profile,
                )
                usage = usage + reply.usage
                output = reply.text
                messages.append(reply)
                new_messages.append(reply)
                await self._store.append(session_id, [reply])
                await self._emit_message("message_end", session_id, reply)

                if reply.stop_reason == "error":
                    error_message = reply.error_message or "model request failed"
                    await self._events.emit(
                        "turn_end",
                        session_id,
                        step=steps,
                        stop_reason=reply.stop_reason,
                    )
                    await self._events.emit(
                        "run_failed",
                        session_id,
                        error_message=error_message,
                        steps=steps,
                        duration_ms=elapsed_ms(),
                    )
                    return result("error", error_message)

                tool_calls = reply.tool_calls
                if not tool_calls:
                    await self._events.emit(
                        "turn_end",
                        session_id,
                        step=steps,
                        stop_reason=reply.stop_reason,
                    )
                    await self._events.emit(
                        "run_finished",
                        session_id,
                        stop_reason="completed",
                        output=output,
                        steps=steps,
                        usage=usage.model_dump(mode="json"),
                        duration_ms=elapsed_ms(),
                    )
                    return result("completed")

                tool_results = await self._run_tool_calls(
                    session_id=session_id,
                    reply=reply,
                    tool_context=tool_context,
                    available=available,
                    truncated=reply.stop_reason == "length",
                )
                messages.extend(tool_results)
                new_messages.extend(tool_results)
                await self._store.append(session_id, tool_results)
                await self._events.emit(
                    "turn_end",
                    session_id,
                    step=steps,
                    stop_reason=reply.stop_reason,
                )

            await self._events.emit(
                "run_finished",
                session_id,
                stop_reason="max_steps",
                output=output,
                steps=steps,
                usage=usage.model_dump(mode="json"),
                duration_ms=elapsed_ms(),
            )
            return result("max_steps")
        except asyncio.CancelledError:
            await self._events.emit(
                "run_cancelled",
                session_id,
                output=output,
                steps=steps,
                usage=usage.model_dump(mode="json"),
                duration_ms=elapsed_ms(),
            )
            raise

    async def _ask(
        self,
        *,
        session_id: str,
        messages: list[Message],
        tool_specs: list[dict[str, Any]],
        profile: AgentProfile,
    ) -> AssistantMessage:
        async def on_delta(delta: Delta) -> None:
            await self._events.emit(
                "message_delta",
                session_id,
                kind=delta.kind,
                delta=delta.text,
            )

        return await self._llm.complete(
            messages,
            tool_specs,
            model=profile.model,
            temperature=profile.temperature,
            max_tokens=profile.max_tokens,
            on_delta=on_delta,
        )

    async def _run_tool_calls(
        self,
        *,
        session_id: str,
        reply: AssistantMessage,
        tool_context: ToolContext,
        available: set[str],
        truncated: bool,
    ) -> list[ToolResultMessage]:
        results: list[ToolResultMessage] = []

        for call in reply.tool_calls:
            await self._events.emit(
                "tool_started",
                session_id,
                tool_call_id=call.id,
                tool_name=call.name,
                arguments=call.arguments,
            )

            result = await self._execute(
                call,
                tool_context=tool_context,
                available=available,
                truncated=truncated,
            )

            # A tool result message is the execution result plus call identity.
            message = ToolResultMessage(
                tool_call_id=call.id,
                tool_name=call.name,
                content=result.content,
                is_error=result.is_error,
                details=_json_safe(result.details),
                duration_ms=result.duration_ms,
            )
            results.append(message)

            # `content` is what the model saw; the raw `details` stays on the
            # tool result message so this payload does not duplicate it.
            await self._events.emit(
                "tool_finished",
                session_id,
                tool_call_id=call.id,
                tool_name=call.name,
                is_error=result.is_error,
                content=result.content,
                duration_ms=result.duration_ms,
            )
            await self._emit_message("message_start", session_id, message)
            await self._emit_message("message_end", session_id, message)

        return results

    async def _execute(
        self,
        call: ToolCallContent,
        *,
        tool_context: ToolContext,
        available: set[str],
        truncated: bool,
    ) -> ToolResult:
        """Run one tool call, or return why it was not safe to run."""
        if truncated:
            # A response cut off by the output limit can contain tool calls
            # whose arguments parsed but are silently incomplete. Do not run
            # any of them; let the model re-issue complete calls.
            return ToolResult(
                content=(
                    f"tool call '{call.name}' was not executed: the response hit "
                    "the output token limit, so its arguments may be truncated. "
                    "Re-issue the tool call with complete arguments."
                ),
                is_error=True,
            )
        if call.arguments_error:
            return ToolResult(
                content=f"tool call '{call.name}' has invalid arguments: "
                f"{call.arguments_error}",
                is_error=True,
            )
        return await self._tools.call(
            call.name,
            call.arguments,
            tool_context,
            available=available,
        )

    async def _emit_message(
        self,
        event_type: Literal["message_start", "message_end"],
        session_id: str,
        message: Message,
    ) -> None:
        await self._events.emit(
            event_type,
            session_id,
            message=message.model_dump(mode="json"),
        )


def _json_safe(value: Any) -> Any:
    """Keep tool output useful in events without breaking JSON serialization."""
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value
