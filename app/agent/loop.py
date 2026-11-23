from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from app.core.ids import new_id
from app.core.llm import LLM
from app.core.messages import (
    AssistantContent,
    AssistantMessage,
    CompactionSummaryMessage,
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
from app.infra.events.types import CompactionReason
from app.infra.llm.estimate import context_tokens, estimate_messages_tokens
from app.infra.session.projection import project
from app.infra.session.protocol import SessionStore
from app.infra.session.types import Entry
from app.infra.tools import ToolContext, ToolRegistry, ToolResult
from app.skills import (
    LoadedSkills,
    Skill,
    find_skill,
    format_skill_block,
    format_skills_for_prompt,
    load_skills,
)

from .compaction import (
    CompactionError,
    CompactionResult,
    NothingToCompact,
    needs_recovery,
    prepare,
    summarize,
)
from .interjections import Interjections
from .profile import AgentProfile

RunStopReason = Literal["completed", "max_steps", "error", "aborted"]

logger = logging.getLogger(__name__)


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
        skills_root: Path | None = None,
    ) -> None:
        self._llm = llm
        self._tools = tools
        self._events = events
        self._store = store
        self._skills_root = skills_root

    async def run(
        self,
        *,
        session_id: str,
        user_input: str,
        profile: AgentProfile,
        interjections: Interjections | None = None,
        skill: str | None = None,
    ) -> RunResult:
        started = time.perf_counter()
        tool_context = ToolContext(session_id=session_id)

        if profile.skills and self._skills_root is None:
            raise ValueError(
                "profile declares skills but SKILLS_DIR is not set"
            )

        loaded = (
            await asyncio.to_thread(
                load_skills, profile.skills, cwd=self._skills_root
            )
            if profile.skills
            else LoadedSkills()
        )
        for diagnostic in loaded.diagnostics:
            logger.warning(
                "skill %s: %s", diagnostic.path, diagnostic.message
            )

        if skill is not None:
            user_input = format_skill_block(
                find_skill(loaded.skills, skill), user_input
            )

        visible_skills = [
            item for item in loaded.skills if not item.disable_model_invocation
        ]
        system_prompt = profile.system_prompt + format_skills_for_prompt(
            visible_skills
        )

        tool_names = list(profile.tools)
        if visible_skills and "read" not in tool_names:
            tool_names.append("read")
        selected_tools = self._tools.select(tool_names)
        available = {tool.name for tool in selected_tools}
        tool_specs = [tool.spec() for tool in selected_tools]
        model = profile.model or self._llm.model
        inbox = interjections if interjections is not None else Interjections()

        record = await self._store.ensure(
            session_id, agent=profile.name, model=model
        )
        if record.model != model:
            await self._store.set_model(session_id, model)
        path = await self._store.path(session_id)

        events = self._events.start_run(session_id)

        user_message = UserMessage(content=user_input)
        messages = [*_context(path, system_prompt), user_message]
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
                "system_prompt": system_prompt,
            },
            current_entry_id=path[-1].id if path else None,
        )

        steps = 0
        output = ""
        usage = Usage()
        in_flight: _InFlight | None = None
        pending: UserMessage | None = None
        recovered = False
        recovery_error: str | None = None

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
            await self._say(session_id, events, step=0, message=user_message)

            while steps < profile.max_steps:
                steps += 1
                await events.emit("turn_start", step=steps)

                reason: CompactionReason | None = None
                if recovery_error is not None:
                    reason = "overflow"
                elif profile.context_window is not None and (
                    context_tokens(messages, tool_specs)
                    > profile.context_window - profile.reserve_tokens
                ):
                    reason = "threshold"

                if reason is not None:
                    try:
                        await self.compact(
                            session_id=session_id,
                            profile=profile,
                            events=events,
                            step=steps,
                            reason=reason,
                            will_retry=reason == "overflow",
                        )
                    except CompactionError:
                        if recovery_error is not None:
                            await events.emit(
                                "run_failed",
                                error_message=recovery_error,
                                error=None,
                                steps=steps,
                                duration_ms=elapsed_ms(),
                            )
                            return result("error", recovery_error)
                    else:
                        messages = _context(
                            await self._store.path(session_id),
                            system_prompt,
                        )
                    recovery_error = None

                if pending is None:
                    pending = inbox.next_steering()

                if pending is not None:
                    await self._say(session_id, events, step=steps, message=pending)
                    messages.append(pending)
                    new_messages.append(pending)
                    pending = None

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

                if not recovered and needs_recovery(reply, profile.max_tokens):
                    recovered = True
                    in_flight = None
                    await self._emit_message(
                        events,
                        "message_end",
                        step=steps,
                        message_id=reply_id,
                        message=reply,
                    )
                    await events.emit(
                        "turn_end", step=steps, stop_reason=reply.stop_reason
                    )
                    recovery_error = (
                        reply.error_message
                        or "the response was truncated before its output limit"
                    )
                    continue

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
                    pending = inbox.next_steering()
                    if pending is None:
                        pending = inbox.next_follow_up()
                    if pending is not None:
                        continue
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
                await events.emit(
                    "turn_end", step=steps, stop_reason=reply.stop_reason
                )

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
                stop_reason="aborted",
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

    async def compact(
        self,
        *,
        session_id: str,
        profile: AgentProfile,
        instructions: str | None = None,
        events: RunEvents | None = None,
        step: int = 0,
        reason: CompactionReason = "manual",
        will_retry: bool = False,
    ) -> CompactionResult:
        entries = await self._store.path(session_id)
        preparation = prepare(
            entries, keep_recent_tokens=profile.keep_recent_tokens
        )
        if preparation is None:
            raise NothingToCompact("nothing to compact in this session")

        if events is not None:
            await events.emit("compaction_start", step=step, reason=reason)

        try:
            summary = await summarize(
                self._llm,
                preparation,
                model=profile.model,
                instructions=instructions,
            )
            entry_id = new_id()
            await self._store.append(
                session_id,
                [
                    CompactionSummaryMessage(
                        summary=summary,
                        tokens_before=preparation.tokens_before,
                        first_kept_entry_id=preparation.first_kept_entry_id,
                    )
                ],
                ids=[entry_id],
            )
        except Exception as exc:
            error = CompactionError(str(exc))
            if events is not None:
                await events.emit(
                    "compaction_end",
                    step=step,
                    reason=reason,
                    tokens_before=preparation.tokens_before,
                    will_retry=False,
                    error_message=str(error),
                )
            raise error from exc

        tokens_after = estimate_messages_tokens(
            project(await self._store.path(session_id))
        )
        if events is not None:
            await events.emit(
                "compaction_end",
                step=step,
                reason=reason,
                tokens_before=preparation.tokens_before,
                tokens_after=tokens_after,
                will_retry=will_retry,
            )
        return CompactionResult(
            entry_id=entry_id,
            summary=summary,
            tokens_before=preparation.tokens_before,
            tokens_after=tokens_after,
        )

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

            message = ToolResultMessage(
                tool_call_id=call.id,
                tool_name=call.name,
                content=result.content,
                is_error=result.is_error,
                details=_json_safe(result.details),
                duration_ms=result.duration_ms,
            )
            results.append(message)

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

    async def _say(
        self,
        session_id: str,
        events: RunEvents,
        *,
        step: int,
        message: Message,
    ) -> None:
        entry_id = new_id()
        await self._emit_message(
            events, "message_start", step=step, message_id=entry_id, message=message
        )
        await self._store.append(session_id, [message], ids=[entry_id])
        await self._emit_message(
            events, "message_end", step=step, message_id=entry_id, message=message
        )


def _context(path: list[Entry], system_prompt: str) -> list[Message]:
    kept = [
        message
        for message in project(path)
        if not isinstance(message, SystemMessage) and not is_aborted(message)
    ]
    return [
        SystemMessage(content=system_prompt),
        *_complete_tool_rounds(kept),
    ]


def _complete_tool_rounds(messages: list[Message]) -> list[Message]:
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
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value
