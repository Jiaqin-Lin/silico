"""The composition layer: one session, one run at a time, one transcript.

`AgentSession` takes the session lease, turns a config into a concrete `Agent`,
persists what the auditor sees through that lease, and decides the outside-world
questions the kernel asks: context size, step limit, overflow recovery, and the
two message queues.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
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
from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.events import AgentEvent, MessageEnd, TurnEnd
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.llm import StreamFn, StreamOptions
from app.core.messages import (
    AssistantMessage,
    Message,
    SystemMessage,
    Usage,
)
from app.core.tools import Tool, ToolContext, ToolRegistry
from app.llm.estimate import context_tokens, estimate_messages_tokens
from app.store.bus import EventBus
from app.store.events import CompactionReason
from app.store.input import InputKind, InputReason, InputStore, QueuedInput
from app.store.lease import (
    Lease,
    LeaseBusy,
    LeasedSessionStore,
    LeaseLost,
    LeaseStore,
)
from app.store.projection import project
from app.store.session import (
    BranchSummaryEntry,
    Entry,
    MessageEntry,
    SessionError,
    SessionStore,
)

from .audit import Auditor
from .compaction import (
    CompactionError,
    CompactionResult,
    NothingToCompact,
    NothingToSummarize,
    Summary,
    collect_branch_entries,
    compaction_entry,
    needs_recovery,
    prepare,
    summarize,
    summarize_branch,
)
from .config import AgentConfig
from .context import (
    compose_system_prompt,
    context_messages,
    convert_to_llm,
    transform_context,
    visible_skills,
)
from .queue import InputQueue
from .skills import (
    LoadedSkills,
    find_skill,
    format_skill_block,
    load_skills,
)

logger = logging.getLogger(__name__)

RunStopReason = Literal["completed", "max_steps", "error", "aborted"]


class CannotFork(SessionError):
    pass


class NotRunning(SessionError):
    pass


class UnknownInput(SessionError):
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


@dataclass(slots=True)
class ForkResult:
    """A fork's run, plus the branch summary it did or did not store."""

    run: RunResult
    summary_entry_id: str | None
    summary_error: str | None


class AgentSession:
    def __init__(
        self,
        *,
        store: SessionStore,
        leases: LeaseStore,
        inputs: InputStore,
        stream_fn: StreamFn,
        tools: ToolRegistry,
        events: EventBus,
        skills_root: Path | None = None,
        lease_ttl_s: float = 60.0,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        if lease_ttl_s <= 0:
            raise ValueError("lease_ttl_s must be positive")
        self._store = store
        self._leases = leases
        self._inputs = inputs
        self._stream_fn = stream_fn
        self._tools = tools
        self._events = events
        self._skills_root = skills_root
        self._lease_ttl_s = lease_ttl_s
        self._clock = clock
        self._ids = ids

    async def say(
        self,
        *,
        session_id: str,
        text: str,
        config: AgentConfig,
        skill: str | None = None,
    ) -> RunResult:
        """Answer one message on the session, extending the path it is on."""
        await self._ensure_session(session_id, config)
        async with self._leased(session_id) as store:
            return await self._run(store, session_id, text, config, skill)

    async def fork(
        self,
        *,
        session_id: str,
        from_entry_id: str,
        text: str,
        config: AgentConfig,
        skill: str | None = None,
        summarize: bool = False,
        summary_instructions: str | None = None,
    ) -> ForkResult:
        """Move the head to a finished answer and answer again on a new branch."""
        # Read before taking the lease: asking for an unknown session must say
        # so, and taking a lease on it would create the row first.
        _require_forkable(await self._store.get_entry(session_id, from_entry_id))
        await self._ensure_session(session_id, config)
        async with self._leased(session_id) as store:
            current_path = await store.path(session_id)
            target_path = await store.path(session_id, up_to=from_entry_id)
            branch = collect_branch_entries(current_path, target_path)
            if summarize and not branch.entries:
                # A fork at the head leaves nothing behind: the caller asked for a
                # summary of an empty branch, which is a mistake worth reporting
                # before the cursor moves or a model call is spent.
                raise NothingToSummarize(
                    f"entry {from_entry_id} ends the branch; there is nothing to "
                    "summarize, so fork without summarize=True"
                )
            await store.move_to(session_id, from_entry_id)

            summary_entry_id: str | None = None
            summary_error: str | None = None
            if summarize:
                try:
                    summary = await summarize_branch(
                        self._stream_fn,
                        branch,
                        tools=self._tools.select(self._tools.names()),
                        model=config.model or self._stream_fn.model,
                        instructions=summary_instructions,
                        token_budget=_branch_token_budget(config),
                    )
                    summary_entry_id = self._ids.new_id()
                    await store.append(
                        session_id,
                        [
                            _branch_summary_entry(
                                summary,
                                current_path,
                                entry_id=summary_entry_id,
                                timestamp=self._clock.now(),
                            )
                        ],
                    )
                except Exception as exc:
                    # A branch summary is context, not a precondition: the fork
                    # still happens and the caller decides what to do about it.
                    logger.warning(
                        "branch summary failed for session %s: %s", session_id, exc
                    )
                    summary_error = str(exc) or type(exc).__name__

            run = await self._run(store, session_id, text, config, skill)

        return ForkResult(
            run=run,
            summary_entry_id=summary_entry_id,
            summary_error=summary_error,
        )

    async def compact(
        self,
        *,
        session_id: str,
        config: AgentConfig,
        instructions: str | None = None,
    ) -> CompactionResult:
        """Summarize the old turns now, without waiting for a threshold."""
        async with self._leased(session_id) as store:
            return await self._compact(
                store,
                session_id=session_id,
                config=config,
                instructions=instructions,
                tools=self._tools.select(self._tools.names()),
            )

    async def steer(self, session_id: str, text: str) -> str:
        """Queue a message for the running turn and return the id that reports it."""
        return await self._push(session_id, "steering", text)

    async def follow_up(self, session_id: str, text: str) -> str:
        """Queue a message for when the agent would stop; returns its id."""
        return await self._push(session_id, "follow_up", text)

    async def input_state(self, session_id: str, input_id: str) -> QueuedInput:
        """What became of a message, by the id `steer` or `follow_up` returned."""
        found = await InputQueue(self._inputs, session_id).get(input_id)
        if found is None:
            raise UnknownInput(f"session {session_id} has no input {input_id}")
        return found

    async def _push(self, session_id: str, kind: InputKind, text: str) -> str:
        try:
            queued = await InputQueue(self._inputs, session_id).push(kind, text)
        except LeaseLost as exc:
            raise NotRunning(f"session {session_id} is not running") from exc
        return queued.id

    async def _ensure_session(self, session_id: str, config: AgentConfig) -> None:
        await self._store.ensure(
            session_id, agent=config.name, model=config.model or self._stream_fn.model
        )

    @asynccontextmanager
    async def _leased(self, session_id: str) -> AsyncIterator[LeasedSessionStore]:
        try:
            lease = await self._leases.acquire(
                session_id, holder=self._ids.new_id(), ttl_s=self._lease_ttl_s
            )
        except LeaseBusy as exc:
            raise SessionBusy(
                f"session {session_id} is already running; wait for it to finish"
            ) from exc

        # Whatever an earlier epoch left open can never be delivered to this
        # one, so close it now: the sender sees an answer instead of `queued`.
        queue = InputQueue(self._inputs, session_id)

        run = asyncio.current_task()
        lost = asyncio.Event()
        keeper = (
            asyncio.create_task(
                self._keep(lease, run, lost), name=f"lease-{session_id}"
            )
            if run is not None
            else None
        )
        try:
            await queue.abandon(epoch=lease.epoch)
            yield LeasedSessionStore(self._store, lease)
        except asyncio.CancelledError:
            # The caller's own cancellation is not ours to translate; a run
            # stopped because its lease was taken over says so.
            if not lost.is_set():
                raise
            raise LeaseLost(
                f"session {session_id} was taken over at epoch {lease.epoch}"
            ) from None
        finally:
            if keeper is not None:
                keeper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keeper
            # A run that never reached its own settle (the lease was taken over,
            # the process died) still owes the sender an answer.
            with contextlib.suppress(Exception):
                await queue.settle(epoch=lease.epoch, reason="aborted")
            await self._leases.release(lease)

    async def _keep(
        self, lease: Lease, run: asyncio.Task[object], lost: asyncio.Event
    ) -> None:
        """Renew the lease while the run lasts; a lost lease ends the run."""
        while True:
            await asyncio.sleep(self._lease_ttl_s / 3)
            try:
                lease = await self._leases.renew(lease, ttl_s=self._lease_ttl_s)
            except LeaseLost:
                logger.error(
                    "session %s lost its lease at epoch %d; stopping the run",
                    lease.session_id,
                    lease.epoch,
                )
                lost.set()
                run.cancel()
                return
            except Exception:
                logger.exception(
                    "could not renew the lease on session %s; retrying",
                    lease.session_id,
                )

    async def _run(
        self,
        store: LeasedSessionStore,
        session_id: str,
        user_input: str,
        config: AgentConfig,
        skill: str | None,
    ) -> RunResult:
        started = self._clock.monotonic_s()
        loaded, system_prompt, selected_tools, model = await self._prepare(config)
        if skill is not None:
            user_input = format_skill_block(
                find_skill(loaded.skills, skill), user_input
            )
        tool_specs = [tool.spec() for tool in selected_tools]

        record = await store.ensure(session_id, agent=config.name, model=model)
        if record.model != model:
            await store.set_model(session_id, model)
        path = await store.path(session_id)
        initial = context_messages(project(path))

        auditor = Auditor(store=store, bus=self._events, ids=self._ids)
        await auditor.start_run(
            session_id,
            agent=config.name,
            input=user_input,
            request={
                "model": model,
                "temperature": config.temperature,
                "max_tokens": config.max_tokens,
                "tools": [spec["function"]["name"] for spec in tool_specs],
                "system_prompt": system_prompt,
            },
            current_entry_id=path[-1].id if path else None,
        )

        state = _RunState()
        queue = InputQueue(self._inputs, session_id)
        epoch = store.lease.epoch

        async def context() -> list[Message]:
            return context_messages(project(await store.path(session_id)))

        def over_threshold(messages: list[Message]) -> bool:
            if config.context_window is None:
                return False
            tokens = context_tokens(
                [SystemMessage(content=system_prompt), *messages], tool_specs
            )
            return tokens > config.context_window - config.reserve_tokens

        async def compact_threshold(messages: list[Message]) -> bool:
            if not over_threshold(messages):
                return False
            try:
                await self._compact(
                    store,
                    session_id=session_id,
                    config=config,
                    tools=selected_tools,
                    auditor=auditor,
                    step=auditor.step,
                    reason="threshold",
                )
            except CompactionError:
                return False
            return True

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            # `max_steps` bounds tool rounds, not answers: a round is the only
            # thing that keeps the loop going, and cutting the answer that would
            # have ended the run drops a follow-up that was about to be read.
            if turn.tool_results:
                state.tool_rounds += 1
                if state.tool_rounds >= config.max_steps:
                    state.max_steps = True
                    return TurnDecision("end")

            if not state.recovered and needs_recovery(turn.message, config.max_tokens):
                state.recovered = True
                auditor.discard_pending()
                try:
                    await self._compact(
                        store,
                        session_id=session_id,
                        config=config,
                        tools=selected_tools,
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
                        messages=await context(), tools=selected_tools
                    ),
                )

            if turn.message.stop_reason == "error":
                state.final_error = turn.message.error_message or "model request failed"
            return None

        async def prepare_request(
            request: PrepareRequestContext,
        ) -> RequestOverrides | None:
            # Threshold compaction runs before the request, because that is when
            # the prompt being asked about is already in the context.
            if not await compact_threshold(request.context.messages):
                return None
            return RequestOverrides(
                context=AgentContext(messages=await context(), tools=selected_tools)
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

        async def take_steering() -> list[Message]:
            messages = await queue.take_steering(epoch=epoch)
            pending = await queue.count("steering", epoch=epoch)
            if messages or pending:
                await auditor.queue_update(
                    kind="steering",
                    taken=len(messages),
                    pending=pending,
                    epoch=epoch,
                )
            return messages

        async def take_follow_up() -> list[Message]:
            messages = await queue.take_follow_up(epoch=epoch)
            pending = await queue.count("follow_up", epoch=epoch)
            if messages or pending:
                await auditor.queue_update(
                    kind="follow_up",
                    taken=len(messages),
                    pending=pending,
                    epoch=epoch,
                )
            return messages

        agent = Agent(
            AgentOptions(
                stream_fn=self._stream_fn,
                clock=self._clock,
                messages=initial,
                tools=selected_tools,
                stream_options=StreamOptions(
                    model=model,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                ),
                tool_context=ToolContext(session_id=session_id),
                transform_context=transform_context(system_prompt),
                convert_to_llm=convert_to_llm,
                prepare_request=prepare_request,
                # `prepare_next_turn` stays unwired on purpose: compaction already
                # runs in `prepare_request`, which sees the same context plus the
                # messages appended after this hook would fire. Wire it when it has
                # a job `prepare_request` cannot do, such as injecting a message
                # between turns or pruning stale tool results.
                finish_turn=finish_turn,
                get_steering_messages=take_steering,
                get_follow_up_messages=take_follow_up,
            )
        )
        unsubscribe_audit = agent.subscribe(auditor.handle)
        unsubscribe_record = agent.subscribe(record)

        def elapsed_ms() -> float:
            return (self._clock.monotonic_s() - started) * 1000

        try:
            await agent.prompt(user_input)
        except asyncio.CancelledError:
            # A cancelled run may have lost its lease; it may no longer write.
            with contextlib.suppress(Exception):
                await queue.settle(epoch=epoch, reason="aborted")
            with contextlib.suppress(LeaseLost):
                await auditor.cancel_run(
                    output=state.last.text if state.last is not None else state.output,
                    steps=auditor.step,
                    usage=state.usage,
                    duration_ms=elapsed_ms(),
                )
            raise
        except Exception as exc:
            with contextlib.suppress(Exception):
                await queue.settle(epoch=epoch, reason="error")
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

        stop_reason: RunStopReason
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
            stop_reason = "error"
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

        # The queue reports the same ending the caller sees: a message the run
        # read is answered, one it never reached is closed and says why.
        await queue.settle(epoch=epoch, reason=_input_reason(stop_reason))

        return RunResult(
            agent=config.name,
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
        self, config: AgentConfig
    ) -> tuple[LoadedSkills, str, list[Tool], str]:
        if config.skills and self._skills_root is None:
            raise ValueError("config declares skills but SKILLS_DIR is not set")

        loaded = (
            await asyncio.to_thread(load_skills, config.skills, cwd=self._skills_root)
            if config.skills
            else LoadedSkills()
        )
        for diagnostic in loaded.diagnostics:
            logger.warning("skill %s: %s", diagnostic.path, diagnostic.message)

        system_prompt = compose_system_prompt(config.system_prompt, loaded.skills)
        tool_names = list(config.tools)
        if visible_skills(loaded.skills) and "read" not in tool_names:
            tool_names.append("read")
        selected_tools = self._tools.select(tool_names)
        model = config.model or self._stream_fn.model
        return loaded, system_prompt, selected_tools, model

    async def _context(
        self, store: LeasedSessionStore, session_id: str
    ) -> list[Message]:
        return context_messages(project(await store.path(session_id)))

    async def _compact(
        self,
        store: LeasedSessionStore,
        *,
        session_id: str,
        config: AgentConfig,
        tools: Sequence[Tool] = (),
        instructions: str | None = None,
        auditor: Auditor | None = None,
        step: int = 0,
        reason: CompactionReason = "manual",
        will_retry: bool = False,
    ) -> CompactionResult:
        entries = await store.path(session_id)
        preparation = prepare(entries, keep_recent_tokens=config.keep_recent_tokens)
        if preparation is None:
            raise NothingToCompact("nothing to compact in this session")

        if auditor is not None:
            await auditor.compaction_start(step=step, reason=reason)

        try:
            summary = await summarize(
                self._stream_fn,
                preparation,
                tools=tools,
                model=config.model,
                instructions=instructions,
            )
            entry_id = self._ids.new_id()
            await store.append(
                session_id,
                [
                    compaction_entry(
                        preparation,
                        summary.text,
                        entry_id=entry_id,
                        read_files=summary.read_files,
                        modified_files=summary.modified_files,
                        timestamp=self._clock.now(),
                    )
                ],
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

        tokens_after = estimate_messages_tokens(project(await store.path(session_id)))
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
            summary=summary.text,
            tokens_before=preparation.tokens_before,
            tokens_after=tokens_after,
        )


def _input_reason(stop_reason: RunStopReason) -> InputReason | None:
    """Why a run's queue closes, in the queue's words; None means answered."""
    match stop_reason:
        case "completed":
            return None
        case "max_steps":
            return "max_steps"
        case "aborted":
            return "aborted"
        case "error":
            return "error"


def _branch_token_budget(config: AgentConfig) -> int:
    """How much of the model window a branch summary may read."""
    window = config.context_window or 128_000
    return max(0, window - config.reserve_tokens)


def _branch_summary_entry(
    summary: Summary,
    old_path: Sequence[Entry],
    *,
    entry_id: str,
    timestamp: datetime,
) -> BranchSummaryEntry:
    return BranchSummaryEntry(
        id=entry_id,
        parent_id=None,
        timestamp=timestamp,
        summary=summary.text,
        from_id=old_path[-1].id if old_path else None,
        read_files=list(summary.read_files),
        modified_files=list(summary.modified_files),
    )


def _require_forkable(entry: Entry) -> None:
    if not isinstance(entry, MessageEntry) or not isinstance(
        entry.message, AssistantMessage
    ):
        kind = entry.message.role if isinstance(entry, MessageEntry) else entry.type
        what = "message" if isinstance(entry, MessageEntry) else "entry"
        raise CannotFork(
            f"entry {entry.id} is a {kind} {what}; a fork starts below "
            "an assistant answer"
        )
    if entry.message.tool_calls:
        raise CannotFork(
            f"entry {entry.id} is a tool call, not a finished answer; wait for "
            "the answer it leads to and fork there"
        )


@dataclass(slots=True)
class _RunState:
    usage: Usage = field(default_factory=Usage)
    messages: list[Message] = field(default_factory=list)
    last: AssistantMessage | None = None
    max_steps: bool = False
    tool_rounds: int = 0
    recovered: bool = False
    final_error: str | None = None

    @property
    def output(self) -> str:
        return self.last.text if self.last is not None else ""


__all__ = [
    "AgentSession",
    "CannotFork",
    "ForkResult",
    "NotRunning",
    "RunResult",
    "RunStopReason",
    "SessionBusy",
    "UnknownInput",
]
