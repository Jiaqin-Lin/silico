from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass
from typing import Any, Literal

from app.core.ids import new_id
from app.core.llm import LLM
from app.core.messages import (
    AssistantContent,
    AssistantMessage,
    Delta,
    Message,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    is_aborted,
)
from app.infra.events.bus import EventBus, RunEvents
from app.infra.session.protocol import SessionStore
from app.infra.tools import ToolContext, ToolRegistry, ToolResult

from .profile import AgentProfile

RunStopReason = Literal["completed", "max_steps", "error"]


class _InFlight:
    def __init__(self, *, entry_id: str, step: int) -> None:
        self.entry_id = entry_id
        self.step = step
        self._text: list[str] = []
        self._thinking: list[str] = []

    def add(self, delta: Delta) -> None:
        if delta.kind == "text":
            self._text.append(delta.text)
        else:
            self._thinking.append(delta.text)

    def message(self, model: str) -> AssistantMessage:
        content: list[AssistantContent] = []
        thinking = "".join(self._thinking)
        if thinking:
            content.append(ThinkingContent(thinking=thinking))
        text = "".join(self._text)
        if text:
            content.append(TextContent(text=text))
        return AssistantMessage(content=content, model=model, stop_reason="aborted")


@dataclass(slots=True)
class RunResult:
    agent: str
    session_id: str
    run_id: str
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
        llm: LLM,
        tools: ToolRegistry,
        events: EventBus,
        store: SessionStore,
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
        """Run one turn, or raise if the transcript cannot be written.

        A model or provider failure is a result: `stop_reason="error"`. A
        storage failure raises, because the turn did not land and returning a
        normal result would hide that. Before any non-cancellation exception
        leaves the loop, it emits `run_failed` best-effort, so a trace does not
        end without a reason.
        """
        started = time.perf_counter()
        tool_context = ToolContext(session_id=session_id)

        selected_tools = self._tools.select(profile.tools)
        available = {tool.name for tool in selected_tools}
        tool_specs = [tool.spec() for tool in selected_tools]
        model = profile.model or self._llm.model

        await self._store.ensure(session_id, agent=profile.name, model=model)
        path = await self._store.path(session_id)

        history = [
            entry.message
            for entry in path
            if not isinstance(entry.message, SystemMessage)
            and not is_aborted(entry.message)
        ]
        history = _complete_tool_rounds(history)

        events = self._events.start_run(session_id)

        user_message = UserMessage(content=user_input)
        messages: list[Message] = [
            SystemMessage(content=profile.system_prompt),
            *history,
            user_message,
        ]
        new_messages: list[Message] = [user_message]

        await events.emit(
            "run_started",
            agent=profile.name,
            input=user_input,
            request={
                "model": model,
                "temperature": profile.temperature,
                "max_tokens": profile.max_tokens,
                "tools": [spec["function"]["name"] for spec in tool_specs],
                "system_prompt": profile.system_prompt,
            },
            current_entry_id=path[-1].id if path else None,
        )

        steps = 0
        output = ""
        usage = Usage()
        in_flight: _InFlight | None = None

        def elapsed_ms() -> float:
            return (time.perf_counter() - started) * 1000

        def result(
            stop_reason: RunStopReason, error_message: str | None = None
        ) -> RunResult:
            return RunResult(
                agent=profile.name,
                session_id=session_id,
                run_id=events.run_id,
                output=output,
                steps=steps,
                usage=usage,
                stop_reason=stop_reason,
                duration_ms=elapsed_ms(),
                messages=new_messages,
                error_message=error_message,
            )

        try:
            user_entry_id = new_id()
            await self._emit_message(
                events,
                "message_start",
                step=0,
                message_id=user_entry_id,
                message=user_message,
            )
            await self._store.append(session_id, [user_message], ids=[user_entry_id])
            await self._emit_message(
                events,
                "message_end",
                step=0,
                message_id=user_entry_id,
                message=user_message,
            )

            while steps < profile.max_steps:
                steps += 1
                await events.emit("turn_start", step=steps)

                reply_id = new_id()
                in_flight = _InFlight(entry_id=reply_id, step=steps)
                await self._emit_message(
                    events,
                    "message_start",
                    step=steps,
                    message_id=reply_id,
                    message=AssistantMessage(model=model),
                )

                reply = await self._ask(
                    events=events,
                    step=steps,
                    message_id=reply_id,
                    in_flight=in_flight,
                    messages=messages,
                    tool_specs=tool_specs,
                    profile=profile,
                )
                usage = usage + reply.usage
                output = reply.text
                messages.append(reply)
                new_messages.append(reply)
                await self._store.append(session_id, [reply], ids=[reply_id])
                await self._emit_message(
                    events,
                    "message_end",
                    step=steps,
                    message_id=reply_id,
                    message=reply,
                )
                in_flight = None

                if reply.stop_reason == "error":
                    error_message = reply.error_message or "model request failed"
                    await events.emit(
                        "turn_end", step=steps, stop_reason=reply.stop_reason
                    )
                    await events.emit(
                        "run_failed",
                        error_message=error_message,
                        error=(
                            reply.error.model_dump(mode="json")
                            if reply.error is not None
                            else None
                        ),
                        steps=steps,
                        duration_ms=elapsed_ms(),
                    )
                    return result("error", error_message)

                tool_calls = reply.tool_calls
                if not tool_calls:
                    await events.emit(
                        "turn_end", step=steps, stop_reason=reply.stop_reason
                    )
                    await events.emit(
                        "run_finished",
                        stop_reason="completed",
                        output=output,
                        steps=steps,
                        usage=usage.model_dump(mode="json"),
                        duration_ms=elapsed_ms(),
                    )
                    return result("completed")

                tool_results = await self._run_tool_calls(
                    session_id=session_id,
                    events=events,
                    step=steps,
                    reply=reply,
                    tool_context=tool_context,
                    available=available,
                    truncated=reply.stop_reason == "length",
                )
                messages.extend(tool_results)
                new_messages.extend(tool_results)
                await events.emit("turn_end", step=steps, stop_reason=reply.stop_reason)

            await events.emit(
                "run_finished",
                stop_reason="max_steps",
                output=output,
                steps=steps,
                usage=usage.model_dump(mode="json"),
                duration_ms=elapsed_ms(),
            )
            return result("max_steps")
        except asyncio.CancelledError:
            if in_flight is not None:
                kept = await self._keep_in_flight(
                    session_id=session_id,
                    events=events,
                    in_flight=in_flight,
                    model=model,
                )
                output = kept or output
            await events.emit(
                "run_cancelled",
                output=output,
                steps=steps,
                usage=usage.model_dump(mode="json"),
                duration_ms=elapsed_ms(),
            )
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                await events.emit(
                    "run_failed",
                    error_message=f"{type(exc).__name__}: {str(exc) or repr(exc)}",
                    error=None,
                    steps=steps,
                    duration_ms=elapsed_ms(),
                )
            raise

    async def _keep_in_flight(
        self,
        *,
        session_id: str,
        events: RunEvents,
        in_flight: _InFlight,
        model: str,
    ) -> str:
        message = in_flight.message(model)
        await self._store.append(session_id, [message], ids=[in_flight.entry_id])
        await self._emit_message(
            events,
            "message_end",
            step=in_flight.step,
            message_id=in_flight.entry_id,
            message=message,
        )
        return message.text

    async def _ask(
        self,
        *,
        events: RunEvents,
        step: int,
        message_id: str,
        in_flight: _InFlight,
        messages: list[Message],
        tool_specs: list[dict[str, Any]],
        profile: AgentProfile,
    ) -> AssistantMessage:
        async def on_delta(delta: Delta) -> None:
            in_flight.add(delta)
            await events.emit(
                "message_delta",
                step=step,
                message_id=message_id,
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
        events: RunEvents,
        step: int,
        reply: AssistantMessage,
        tool_context: ToolContext,
        available: set[str],
        truncated: bool,
    ) -> list[ToolResultMessage]:
        results: list[ToolResultMessage] = []

        for call in reply.tool_calls:
            await events.emit(
                "tool_started",
                step=step,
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

            # Stored first, then announced: `message_id` names an entry that
            # already holds the content and the raw `details`.
            entry_id = new_id()
            await self._store.append(session_id, [message], ids=[entry_id])
            await events.emit(
                "tool_finished",
                step=step,
                tool_call_id=call.id,
                tool_name=call.name,
                message_id=entry_id,
                is_error=result.is_error,
                content=result.content,
                duration_ms=result.duration_ms,
            )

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
        events: RunEvents,
        event_type: Literal["message_start", "message_end"],
        *,
        step: int,
        message_id: str,
        message: Message,
    ) -> None:
        await events.emit(
            event_type,
            step=step,
            message_id=message_id,
            message=message.model_dump(mode="json"),
        )


def _complete_tool_rounds(messages: list[Message]) -> list[Message]:
    """Drop a round of tool calls whose results were never all stored.

    A run cancelled (or a process killed) while a tool was running leaves an
    answer that asks for results which do not exist. Providers reject that
    shape, so the round is left out of what the model reads next. The tree keeps
    it: what happened is still in the transcript, it is only not replayed.

    The incomplete round is not necessarily the last one: the next user message
    is written below whatever entry the run stopped on, so a cancelled tool
    round can sit in the middle of the path. Drop that round -- and any of its
    results that did land -- but keep what came after it.
    """
    answered = {
        message.tool_call_id
        for message in messages
        if isinstance(message, ToolResultMessage)
    }
    dropped: set[str] = set()
    kept: list[Message] = []
    for message in messages:
        if isinstance(message, AssistantMessage) and message.tool_calls:
            calls = {call.id for call in message.tool_calls}
            if not calls <= answered:
                dropped |= calls
                continue
        if isinstance(message, ToolResultMessage) and message.tool_call_id in dropped:
            continue
        kept.append(message)
    return kept


def _json_safe(value: Any) -> Any:
    """Keep tool output useful in events without breaking JSON serialization."""
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value
