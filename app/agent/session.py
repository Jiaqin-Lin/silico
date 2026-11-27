"""The composition layer: one session, one run at a time, one transcript.

`AgentSession` turns a profile into a concrete `Agent`, persists what the
auditor sees, and decides the outside-world questions the kernel asks:
context size, step limit, overflow recovery, and the two message queues.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.core.agent import Agent, AgentOptions
from app.core.agent_loop import (
    AgentContext,
    PrepareRequestContext,
    RequestOverrides,
    TurnContext,
    TurnDecision,
)
from app.core.events import AgentEvent, MessageEnd, TurnEnd
from app.core.ids import new_id
from app.core.llm import StreamFn, StreamOptions
from app.core.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    Message,
    SystemMessage,
    Usage,
)
from app.core.tools import Tool, ToolContext, ToolRegistry
from app.llm.estimate import context_tokens, estimate_messages_tokens
from app.store.bus import EventBus
from app.store.events import CompactionReason
from app.store.projection import project
from app.store.session import SessionError, SessionStore

from .audit import Auditor
from .compaction import (
    CompactionError,
    CompactionResult,
    NothingToCompact,
    needs_recovery,
    prepare,
    summarize,
)
from .context import build_transform_context, context_messages
from .profile import AgentProfile
from .queue import InputQueue
from .skills import (
    LoadedSkills,
    find_skill,
    format_skill_block,
    format_skills_for_prompt,
    load_skills,
)

logger = logging.getLogger(__name__)

RunStopReason = Literal["completed", "max_steps", "error", "aborted"]


class CannotFork(SessionError):
    pass


class NotRunning(SessionError):
    pass


class SessionBusy(SessionError):
    pass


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


class AgentSession:
    def __init__(
        self,
        *,
        store: SessionStore,
        stream_fn: StreamFn,
        tools: ToolRegistry,
        events: EventBus,
        skills_root: Path | None = None,
        max_output_chars: int = 8000,
    ) -> None:
        self._store = store
        self._stream_fn = stream_fn
        self._tools = tools
        self._events = events
        self._skills_root = skills_root
        self._max_output_chars = max_output_chars
        self._runs: dict[str, InputQueue] = {}

    @contextmanager
    def _exclusive(self, session_id: str) -> Iterator[InputQueue]:
        if session_id in self._runs:
            raise SessionBusy(
                f"session {session_id} is already running; wait for it to finish"
            )
        inbox = InputQueue()
        self._runs[session_id] = inbox
        try:
            yield inbox
        finally:
            del self._runs[session_id]

    def _inbox(self, session_id: str) -> InputQueue:
        inbox = self._runs.get(session_id)
        if inbox is None:
            raise NotRunning(f"session {session_id} is not running")
        return inbox

    def steer(self, session_id: str, text: str) -> None:
        self._inbox(session_id).steer(text)

    def follow_up(self, session_id: str, text: str) -> None:
        self._inbox(session_id).follow_up(text)

    async def say(
        self,
        *,
        session_id: str,
        text: str,
        profile: AgentProfile,
        skill: str | None = None,
    ) -> RunResult:
        with self._exclusive(session_id) as inbox:
            return await self._run(session_id, text, profile, inbox, skill)

    async def run(
        self,
        *,
        session_id: str,
        user_input: str,
        profile: AgentProfile,
        interjections: InputQueue | None = None,
        skill: str | None = None,
    ) -> RunResult:
        """Run one input against an explicit queue; `say` uses the session's queue."""
        return await self._run(
            session_id,
            user_input,
            profile,
            interjections or InputQueue(),
            skill,
        )

    async def compact(
        self,
        *,
        session_id: str,
        profile: AgentProfile,
        instructions: str | None = None,
    ) -> CompactionResult:
        with self._exclusive(session_id):
            return await self._compact(
                session_id=session_id,
                profile=profile,
                instructions=instructions,
            )

    async def fork(
        self,
        *,
        session_id: str,
        from_entry_id: str,
        text: str,
        profile: AgentProfile,
        skill: str | None = None,
    ) -> RunResult:
        with self._exclusive(session_id) as inbox:
            entry = await self._store.get_entry(session_id, from_entry_id)
            if entry.kind != "assistant":
                raise CannotFork(
                    f"entry {entry.id} is a {entry.kind} message; a fork starts below "
                    "an assistant answer"
                )
            if entry.message.tool_calls:
                raise CannotFork(
                    f"entry {entry.id} is a tool call, not a finished answer; wait for "
                    "the answer it leads to and fork there"
                )
            await self._store.move_to(session_id, from_entry_id)
            return await self._run(session_id, text, profile, inbox, skill)

    async def _run(
        self,
        session_id: str,
        user_input: str,
        profile: AgentProfile,
        inbox: InputQueue,
        skill: str | None,
    ) -> RunResult:
        started = time.perf_counter()
        loaded, system_prompt, selected_tools, model = await self._prepare(profile)
        if skill is not None:
            user_input = format_skill_block(
                find_skill(loaded.skills, skill), user_input
            )
        tool_specs = [tool.spec() for tool in selected_tools]

        record = await self._store.ensure(
            session_id, agent=profile.name, model=model
        )
        if record.model != model:
            await self._store.set_model(session_id, model)
        path = await self._store.path(session_id)
        initial = context_messages(project(path))

        auditor = Auditor(store=self._store, bus=self._events)
        await auditor.start_run(
            session_id,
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

        state = _RunState()

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            if turn.message.stop_reason not in ("error", "aborted") and (
                auditor.step >= profile.max_steps
            ):
                state.max_steps = True
                return TurnDecision("end")

            if not state.recovered and needs_recovery(
                turn.message, profile.max_tokens
            ):
                state.recovered = True
                auditor.discard_pending()
                try:
                    await self._compact(
                        session_id=session_id,
                        profile=profile,
                        auditor=auditor,
                        step=auditor.step,
                        reason="overflow",
                        will_retry=True,
                    )
                except CompactionError:
                    state.final_error = (
                        turn.message.error_message
                        or "the response was truncated before its output limit"
                    )
                    return TurnDecision("end")
                return TurnDecision(
                    "continue",
                    context=AgentContext(
                        messages=await self._context(session_id),
                        tools=selected_tools,
                    ),
                )

            if turn.message.stop_reason == "error":
                state.final_error = (
                    turn.message.error_message or "model request failed"
                )
            return None

        async def prepare_request(
            request: PrepareRequestContext,
        ) -> RequestOverrides | None:
            if profile.context_window is None:
                return None
            tokens = context_tokens(
                [SystemMessage(content=system_prompt), *request.context.messages],
                tool_specs,
            )
            if tokens <= profile.context_window - profile.reserve_tokens:
                return None
            try:
                await self._compact(
                    session_id=session_id,
                    profile=profile,
                    auditor=auditor,
                    step=auditor.step,
                    reason="threshold",
                )
            except CompactionError:
                return None
            return RequestOverrides(
                context=AgentContext(
                    messages=await self._context(session_id),
                    tools=selected_tools,
                )
            )

        async def record(event: AgentEvent) -> None:
            if isinstance(event, TurnEnd):
                if isinstance(event.message, AssistantMessage):
                    state.usage = state.usage + event.message.usage
            elif isinstance(event, MessageEnd) and isinstance(
                event.message, AssistantMessage
            ):
                state.last = event.message
            elif event.type == "agent_end":
                state.messages = list(event.messages)

        async def steering() -> list[Message]:
            return inbox.take_steering()

        async def follow_ups() -> list[Message]:
            return inbox.take_follow_up()

        agent = Agent(
            AgentOptions(
                stream_fn=self._stream_fn,
                messages=initial,
                tools=selected_tools,
                stream_options=StreamOptions(
                    model=model,
                    temperature=profile.temperature,
                    max_tokens=profile.max_tokens,
                ),
                tool_context=ToolContext(session_id=session_id),
                transform_context=build_transform_context(system_prompt),
                prepare_request=prepare_request,
                finish_turn=finish_turn,
                get_steering_messages=steering,
                get_follow_up_messages=follow_ups,
                max_output_chars=self._max_output_chars,
            )
        )
        unsubscribe_audit = agent.subscribe(auditor.handle)
        unsubscribe_record = agent.subscribe(record)

        def elapsed_ms() -> float:
            return (time.perf_counter() - started) * 1000

        try:
            await agent.prompt(user_input)
        except asyncio.CancelledError:
            await auditor.cancel_run(
                output=state.last.text if state.last is not None else state.output,
                steps=auditor.step,
                usage=state.usage,
                duration_ms=elapsed_ms(),
            )
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                await auditor.fail_run(
                    error_message=f"{type(exc).__name__}: {str(exc) or repr(exc)}",
                    error=None,
                    steps=auditor.step,
                    duration_ms=elapsed_ms(),
                )
            raise
        finally:
            unsubscribe_audit()
            unsubscribe_record()

        error_message = state.final_error
        if (
            error_message is None
            and state.last is not None
            and state.last.stop_reason == "error"
        ):
            error_message = state.last.error_message or "model request failed"

        if error_message is not None:
            await auditor.fail_run(
                error_message=error_message,
                error=(
                    state.last.error.model_dump(mode="json")
                    if state.last is not None and state.last.error is not None
                    else None
                ),
                steps=auditor.step,
                duration_ms=elapsed_ms(),
            )
            stop_reason: RunStopReason = "error"
        elif state.max_steps:
            await auditor.finish_run(
                stop_reason="max_steps",
                output=state.output,
                steps=auditor.step,
                usage=state.usage,
                duration_ms=elapsed_ms(),
            )
            stop_reason = "max_steps"
        else:
            await auditor.finish_run(
                stop_reason="completed",
                output=state.output,
                steps=auditor.step,
                usage=state.usage,
                duration_ms=elapsed_ms(),
            )
            stop_reason = "completed"

        return RunResult(
            agent=profile.name,
            session_id=session_id,
            run_id=auditor.run_id,
            output=state.output,
            steps=auditor.step,
            usage=state.usage,
            stop_reason=stop_reason,
            duration_ms=elapsed_ms(),
            messages=state.messages,
            error_message=error_message,
        )

    async def _prepare(
        self, profile: AgentProfile
    ) -> tuple[LoadedSkills, str, list[Tool], str]:
        if profile.skills and self._skills_root is None:
            raise ValueError("profile declares skills but SKILLS_DIR is not set")

        loaded = (
            await asyncio.to_thread(
                load_skills, profile.skills, cwd=self._skills_root
            )
            if profile.skills
            else LoadedSkills()
        )
        for diagnostic in loaded.diagnostics:
            logger.warning("skill %s: %s", diagnostic.path, diagnostic.message)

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
        model = profile.model or self._stream_fn.model
        return loaded, system_prompt, selected_tools, model

    async def _context(self, session_id: str) -> list[Message]:
        return context_messages(project(await self._store.path(session_id)))

    async def _compact(
        self,
        *,
        session_id: str,
        profile: AgentProfile,
        instructions: str | None = None,
        auditor: Auditor | None = None,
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

        if auditor is not None:
            await auditor.compaction_start(step=step, reason=reason)

        try:
            summary = await summarize(
                self._stream_fn,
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
            if auditor is not None:
                await auditor.compaction_end(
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
        if auditor is not None:
            await auditor.compaction_end(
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


@dataclass(slots=True)
class _RunState:
    usage: Usage = field(default_factory=Usage)
    messages: list[Message] = field(default_factory=list)
    last: AssistantMessage | None = None
    max_steps: bool = False
    recovered: bool = False
    final_error: str | None = None

    @property
    def output(self) -> str:
        return self.last.text if self.last is not None else ""


__all__ = [
    "AgentSession",
    "CannotFork",
    "NotRunning",
    "RunResult",
    "RunStopReason",
    "SessionBusy",
]
