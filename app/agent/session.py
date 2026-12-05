"""The composition layer: one session, one run at a time, one transcript.

`AgentSession` binds one session object to one file. It decides the questions
the kernel asks: context size, step limit, overflow recovery, model and
thinking level, and the two message queues. It also repairs the one damage a
crashed process leaves behind: a tool round whose results were not all written.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from app.core.agent import Agent, AgentEventListener, AgentOptions
from app.core.agent_loop import AgentContext, TurnContext, TurnDecision
from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.events import (
    AgentEnd,
    AgentEvent,
    MessageEnd,
    TurnEnd,
    TurnStart,
)
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.llm import (
    THINKING_LEVELS,
    ModelCatalog,
    StreamFn,
    StreamOptions,
    ThinkingLevel,
)
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    Message,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.core.tools import Tool, ToolContext, ToolRegistry
from app.llm.estimate import context_tokens, conversation_tokens
from app.store.projection import project
from app.store.session import (
    BranchSummaryEntry,
    CompactionReason,
    Entry,
    MessageEntry,
    ModelChangeEntry,
    SessionError,
    SessionInfoEntry,
    SessionRecord,
    SessionStore,
    ThinkingLevelChangeEntry,
)

from .catalog import UnknownAgent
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
    with_system_prompt,
)
from .prompt import prepare_attachments, user_content
from .queue import InputCloseReason, InputQueue, NotRunning, QueuedInput, UnknownInput
from .skills import (
    LoadedSkills,
    Skill,
    find_skill,
    format_skill_block,
    load_skills,
)
from .transcript import Transcript

logger = logging.getLogger(__name__)

RunStopReason = Literal["completed", "max_steps", "error"]

INTERRUPTED_TOOL_RESULT = (
    "The tool call was interrupted before its result was recorded. It may have "
    "run; check the workspace before repeating it."
)


class NotABranchPoint(SessionError):
    """The entry a branch switch named is not below a finished answer."""


class SessionBusy(SessionError):
    """Another run holds this session's run lock."""


@dataclass(slots=True)
class RunResult:
    """What one `say` produced, independent of how it was displayed."""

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
class BranchResult:
    """A branch switch, plus the branch summary it did or did not store."""

    summary_entry_id: str | None
    summary_error: str | None


@dataclass(slots=True)
class TreeResult:
    """A tree's run, plus the branch summary it did or did not store."""

    run: RunResult
    summary_entry_id: str | None
    summary_error: str | None


@dataclass(frozen=True, slots=True)
class ContextStats:
    """The context the next request would send, and the window it must fit."""

    tokens: int
    window: int | None
    reserve_tokens: int
    model: str
    thinking_level: ThinkingLevel | None
    usage: Usage


@dataclass(frozen=True, slots=True)
class CompactionPreview:
    """What a manual compaction would replace, before any model is called."""

    messages: int
    tokens_before: int
    keep_recent_tokens: int


@dataclass(frozen=True, slots=True)
class CompactionNotice:
    """One compaction's start or end, for a window that draws progress."""

    phase: Literal["start", "end"]
    reason: CompactionReason
    tokens_before: int = 0
    tokens_after: int = 0
    entry_id: str | None = None
    error: str | None = None


CompactionListener = Callable[[CompactionNotice], None]


class AgentSession:
    """One session file, one run at a time, and the events its window sees."""

    def __init__(
        self,
        *,
        store: SessionStore,
        record: SessionRecord,
        stream_fn: StreamFn,
        tools: ToolRegistry,
        agent: AgentConfig | None = None,
        models: ModelCatalog | None = None,
        skills_root: Path | None = None,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        if agent is not None and agent.id != record.agent:
            raise ValueError(
                f"agent {agent.id!r} does not match session {record.id}'s "
                f"agent {record.agent!r}"
            )
        self._store = store
        self._record = record
        self._agent = agent
        self._stream_fn = stream_fn
        self._models = models
        self._tools = tools
        self._skills_root = skills_root
        self._clock = clock
        self._ids = ids
        self._queue = InputQueue(clock=clock, ids=ids)
        self._transcript = Transcript(
            store=store, session_id=record.id, clock=clock, ids=ids
        )
        # Index 0 is always the transcript: every message reaches the file
        # before any window hears about it. `close()` rebuilds this list to
        # that single entry instead of emptying it.
        self._listeners: list[AgentEventListener] = [self._transcript.handle]
        self._compaction_listeners: list[CompactionListener] = []
        self._run_lock = asyncio.Lock()
        self._run_started_at: datetime | None = None

    @property
    def id(self) -> str:
        """The session id, the same one the header and the file name carry."""
        return self._record.id

    @property
    def cwd(self) -> str:
        """The workspace a tool resolves relative paths against."""
        return self._record.cwd

    @property
    def agent_id(self) -> str:
        """The permanent agent id this session's file records."""
        return self._record.agent

    def subscribe(self, listener: AgentEventListener) -> Callable[[], None]:
        """Forward each run's events to `listener`; returns the unsubscribe."""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def subscribe_compaction(self, listener: CompactionListener) -> Callable[[], None]:
        """Report compaction start and end to `listener`; returns the unsubscribe."""
        self._compaction_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._compaction_listeners:
                self._compaction_listeners.remove(listener)

        return unsubscribe

    @property
    def is_running(self) -> bool:
        """Whether this process's session object currently holds the run lock."""
        return self._run_lock.locked()

    async def skills(self) -> list[Skill]:
        """Every skill this session's agent may use, loaded from the build."""
        config = self._agent_config()
        if not config.skills:
            return []
        if self._skills_root is None:
            raise ValueError("config declares skills but this build has no skills dir")
        loaded = await asyncio.to_thread(
            load_skills, config.skills, cwd=self._skills_root
        )
        return loaded.skills

    async def context_stats(self) -> ContextStats:
        """The token count the next request would start with, without running."""
        config = self._agent_config()
        path = await self._store.path(self.id)
        _, system_prompt, selected_tools = await self._prepare(config)
        messages = context_messages(project(path))
        tokens = context_tokens(
            with_system_prompt(system_prompt, messages),
            [tool.spec() for tool in selected_tools],
        )
        return ContextStats(
            tokens=tokens,
            window=config.context_window,
            reserve_tokens=config.reserve_tokens,
            model=_model_on_path(path) or self._stream_fn.model,
            thinking_level=_level_on_path(path),
            usage=_usage_on_path(path),
        )

    async def compaction_preview(self) -> CompactionPreview | None:
        """The turns a manual compaction would summarize, or None if too little."""
        config = self._agent_config()
        entries = await self._store.path(self.id)
        preparation = prepare(entries, keep_recent_tokens=config.keep_recent_tokens)
        if preparation is None:
            return None
        return CompactionPreview(
            messages=len(preparation.messages),
            tokens_before=preparation.tokens_before,
            keep_recent_tokens=config.keep_recent_tokens,
        )

    async def say(
        self,
        text: str,
        *,
        skill: str | None = None,
        images: Sequence[ImageContent] | None = None,
    ) -> RunResult:
        """Answer one message, optionally with images, for this session's agent."""
        config = self._agent_config()
        async with self._running():
            return await self._run(text, config, skill, images)

    async def switch_branch(
        self,
        *,
        from_entry_id: str,
        summarize: bool = False,
        summary_instructions: str | None = None,
    ) -> BranchResult:
        """Move the leaf to a finished answer without sending a request."""
        async with self._running():
            return await self._switch_branch(
                from_entry_id=from_entry_id,
                summarize=summarize,
                summary_instructions=summary_instructions,
            )

    async def tree(
        self,
        *,
        from_entry_id: str,
        text: str,
        skill: str | None = None,
        images: Sequence[ImageContent] | None = None,
        summarize: bool = False,
        summary_instructions: str | None = None,
    ) -> TreeResult:
        """Move the leaf to a finished answer and answer again from there."""
        config = self._agent_config()
        async with self._running():
            branch = await self._switch_branch(
                from_entry_id=from_entry_id,
                summarize=summarize,
                summary_instructions=summary_instructions,
            )
            run = await self._run(text, config, skill, images)
        return TreeResult(
            run=run,
            summary_entry_id=branch.summary_entry_id,
            summary_error=branch.summary_error,
        )

    async def compact(
        self,
        *,
        instructions: str | None = None,
    ) -> CompactionResult:
        """Summarize the old turns now, without waiting for a threshold."""
        config = self._agent_config()
        async with self._running():
            return await self._compact(
                config=config,
                tools=self._tools.select(self._tools.names()),
                instructions=instructions,
            )

    async def steer(
        self, text: str, *, images: Sequence[ImageContent] | None = None
    ) -> str:
        """Queue a message for the running turn and return the id that reports it."""
        return await self._push("steering", text, images)

    async def follow_up(
        self, text: str, *, images: Sequence[ImageContent] | None = None
    ) -> str:
        """Queue a message for when the agent would stop; returns its id."""
        return await self._push("follow_up", text, images)

    async def input_state(self, input_id: str) -> QueuedInput:
        """What became of a message, by the id `steer` or `follow_up` returned."""
        found = self._queue.get(input_id)
        if found is None:
            raise UnknownInput(f"session {self.id} has no input {input_id}")
        return found

    async def set_model(self, model: str) -> None:
        """Use `model` from the next request on; writes a `model_change` entry."""
        if self._models is not None:
            self._models.model_info(model)
        await self._append(
            ModelChangeEntry(
                id=self._ids.new_id(),
                parent_id=None,
                timestamp=self._clock.now(),
                model=model,
            )
        )

    async def set_thinking_level(self, level: ThinkingLevel) -> None:
        """Use `level` from the next request on; writes the change to the file."""
        if level not in THINKING_LEVELS:
            raise ValueError(f"unknown thinking level {level!r}")
        await self._append(
            ThinkingLevelChangeEntry(
                id=self._ids.new_id(),
                parent_id=None,
                timestamp=self._clock.now(),
                level=level,
            )
        )

    async def rename(self, name: str) -> None:
        """Show this session under `name` in listings and windows."""
        await self._append(
            SessionInfoEntry(
                id=self._ids.new_id(),
                parent_id=None,
                timestamp=self._clock.now(),
                name=name,
            )
        )

    async def close(self) -> None:
        """Stop forwarding events to windows; the file keeps being written."""
        self._listeners = [self._transcript.handle]
        self._queue.finish_run("aborted")

    async def _switch_branch(
        self,
        *,
        from_entry_id: str,
        summarize: bool,
        summary_instructions: str | None,
    ) -> BranchResult:
        config = self._agent_config()
        target = await self._store.get_entry(self.id, from_entry_id)
        _require_branch_point(target)
        current_path = await self._store.path(self.id)
        target_path = await self._store.path(self.id, up_to=from_entry_id)
        branch = collect_branch_entries(current_path, target_path)
        if summarize and not branch.entries:
            # A switch at the head leaves nothing behind: the caller asked for
            # a summary of an empty branch, which is a mistake worth reporting
            # before the leaf moves or a model call is spent.
            raise NothingToSummarize(
                f"entry {from_entry_id} ends the branch; there is nothing to "
                "summarize, so call again without summarize=True"
            )
        await self._store.set_leaf(self.id, from_entry_id)

        summary_entry_id: str | None = None
        summary_error: str | None = None
        if summarize:
            try:
                summary = await summarize_branch(
                    self._stream_fn,
                    branch,
                    tools=self._tools.select(self._tools.names()),
                    model=_model_on_path(current_path) or self._stream_fn.model,
                    instructions=summary_instructions,
                    token_budget=_branch_token_budget(config),
                )
                entry_id = self._ids.new_id()
                await self._store.append(
                    self.id,
                    [
                        _branch_summary_entry(
                            summary,
                            current_path,
                            entry_id=entry_id,
                            timestamp=self._clock.now(),
                        )
                    ],
                )
                summary_entry_id = entry_id
            except Exception as exc:
                # A branch summary is context, not a precondition: the switch
                # still happens and the caller decides what to do about it.
                logger.warning("branch summary failed for session %s: %s", self.id, exc)
                summary_error = str(exc) or type(exc).__name__

        return BranchResult(
            summary_entry_id=summary_entry_id,
            summary_error=summary_error,
        )

    async def _append(self, entry: Entry) -> None:
        await self._store.append(self.id, [entry])

    def _agent_config(self) -> AgentConfig:
        """The config this session runs, or an error saying why it cannot."""
        if self._agent is None:
            raise UnknownAgent(
                f"agent {self.agent_id!r} is not in this build; this session's "
                "history can be read, but it cannot be continued"
            )
        return self._agent

    async def _push(
        self,
        kind: Literal["steering", "follow_up"],
        text: str,
        images: Sequence[ImageContent] | None,
    ) -> str:
        text, normalized = await prepare_attachments(text, images)
        try:
            return self._queue.push(kind, text, normalized).id
        except NotRunning as exc:
            raise NotRunning(f"session {self.id} is not running") from exc

    @asynccontextmanager
    async def _running(self):
        if self._run_lock.locked():
            since = self._run_started_at.isoformat()
            raise SessionBusy(
                f"session {self.id} is already running since {since}; wait for it "
                "to finish"
            )
        await self._run_lock.acquire()
        self._run_started_at = self._clock.now()
        try:
            yield
        finally:
            self._run_lock.release()

    async def _run(
        self,
        user_input: str,
        config: AgentConfig,
        skill: str | None,
        images: Sequence[ImageContent] | None = None,
    ) -> RunResult:
        started = self._clock.monotonic_s()
        user_input, attachments = await prepare_attachments(user_input, images)
        loaded, system_prompt, selected_tools = await self._prepare(config)
        if skill is not None:
            user_input = format_skill_block(
                find_skill(loaded.skills, skill), user_input
            )
        prompt = UserMessage(
            content=user_content(user_input, attachments),
            timestamp=self._clock.now(),
        )

        await self._repair_trailing_tool_round()

        state = _RunState(run_id=self._ids.new_id())
        self._queue.start_run()
        tool_specs = [tool.spec() for tool in selected_tools]

        async def history() -> list[Message]:
            """The stored conversation as the model may see it, without the prompt."""
            return context_messages(project(await self._store.path(self.id)))

        def over_threshold(messages: list[Message]) -> bool:
            if config.context_window is None:
                return False
            tokens = context_tokens(
                with_system_prompt(system_prompt, messages), tool_specs
            )
            return tokens > config.context_window - config.reserve_tokens

        async def compact_threshold(messages: list[Message]) -> bool:
            if not over_threshold(messages):
                return False
            try:
                await self._compact(
                    config=config,
                    tools=selected_tools,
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
                await self._hide_last_answer()
                try:
                    await self._compact(
                        config=config,
                        tools=selected_tools,
                        reason="overflow",
                    )
                except CompactionError:
                    state.final_error = (
                        turn.message.error_message
                        or "the response was truncated before its output limit"
                    )
                    return TurnDecision("end")
                # `continue` is the kernel's only way to re-send a turn: the
                # compacted history replaces the one the failed request used.
                return TurnDecision(
                    "continue",
                    context=AgentContext(
                        messages=await history(), tools=selected_tools
                    ),
                )

            if turn.message.stop_reason == "error":
                state.final_error = turn.message.error_message or "model request failed"
            return None

        async def get_request_options() -> StreamOptions:
            """This request's model settings, read from the file every time."""
            path = await self._store.path(self.id)
            return StreamOptions(
                model=_model_on_path(path) or self._stream_fn.model,
                temperature=config.temperature,
                max_tokens=config.max_tokens,
                thinking_level=_level_on_path(path),
            )

        async def prepare_request() -> AgentContext | None:
            # Threshold compaction runs before the request, because that is when
            # the prompt being asked about is already in the context. The check
            # measures the same projection the request will send, system prompt
            # included by `over_threshold`; compaction rewrites the file, so the
            # history is read again for the request itself.
            messages = await history()
            if await compact_threshold(messages):
                messages = await history()
            return AgentContext(messages=messages, tools=selected_tools)

        async def record(event: AgentEvent) -> None:
            if isinstance(event, TurnStart):
                state.steps += 1
            elif isinstance(event, TurnEnd):
                if isinstance(event.message, AssistantMessage):
                    state.usage = state.usage + event.message.usage
            elif isinstance(event, MessageEnd) and isinstance(
                event.message, AssistantMessage
            ):
                state.last = event.message
            elif isinstance(event, AgentEnd):
                state.messages = list(event.messages)

        async def take_steering() -> list[Message]:
            return self._queue.take_steering()

        async def take_follow_up() -> list[Message]:
            return self._queue.take_follow_up()

        agent = Agent(
            AgentOptions(
                stream_fn=self._stream_fn,
                tools=selected_tools,
                get_request_options=get_request_options,
                tool_context=ToolContext(
                    session_id=self.id,
                    cwd=Path(self.cwd),
                ),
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
        agent.subscribe(record)
        for listener in self._listeners:
            agent.subscribe(listener)

        def elapsed_ms() -> float:
            return (self._clock.monotonic_s() - started) * 1000

        try:
            await agent.prompt(prompt)
        except asyncio.CancelledError:
            self._queue.finish_run("aborted")
            raise
        except Exception:
            self._queue.finish_run("error")
            raise

        error_message = state.final_error

        stop_reason: RunStopReason
        if error_message is not None:
            stop_reason = "error"
        elif state.max_steps:
            stop_reason = "max_steps"
        else:
            stop_reason = "completed"

        # The queue reports the same ending the caller sees: a message the run
        # read is answered, one it never reached is closed and says why.
        self._queue.finish_run(_input_reason(stop_reason))

        return RunResult(
            agent=config.id,
            session_id=self.id,
            run_id=state.run_id,
            output=state.output,
            steps=state.steps,
            usage=state.usage,
            stop_reason=stop_reason,
            duration_ms=elapsed_ms(),
            messages=state.messages,
            error_message=error_message,
        )

    async def _prepare(
        self, config: AgentConfig
    ) -> tuple[LoadedSkills, str, list[Tool]]:
        if config.skills and self._skills_root is None:
            raise ValueError("config declares skills but this build has no skills dir")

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
        return loaded, system_prompt, self._tools.select(tool_names)

    async def _repair_trailing_tool_round(self) -> None:
        """Answer the tool calls a dead process left without results."""
        path = await self._store.path(self.id)
        last = _trailing_assistant_call(path)
        if last is None:
            return
        entry, recorded = last
        missing = [call for call in entry.message.tool_calls if call.id not in recorded]
        if not missing:
            return
        await self._store.append(
            self.id,
            [
                MessageEntry(
                    id=self._ids.new_id(),
                    parent_id=None,
                    timestamp=self._clock.now(),
                    message=ToolResultMessage(
                        tool_call_id=call.id,
                        tool_name=call.name,
                        content=[TextContent(text=INTERRUPTED_TOOL_RESULT)],
                        is_error=True,
                    ),
                )
                for call in missing
            ],
        )

    async def _hide_last_answer(self) -> None:
        entry_id = self._transcript.last_assistant_entry_id
        if entry_id is not None:
            await self._transcript.hide(entry_id)

    async def _compact(
        self,
        *,
        config: AgentConfig,
        tools: Sequence[Tool] = (),
        instructions: str | None = None,
        reason: CompactionReason = "manual",
    ) -> CompactionResult:
        entries = await self._store.path(self.id)
        preparation = prepare(entries, keep_recent_tokens=config.keep_recent_tokens)
        if preparation is None:
            raise NothingToCompact("nothing to compact in this session")

        self._notify_compaction(
            CompactionNotice(
                phase="start",
                reason=reason,
                tokens_before=preparation.tokens_before,
            )
        )

        try:
            summary = await summarize(
                self._stream_fn,
                preparation,
                tools=tools,
                model=_model_on_path(entries) or self._stream_fn.model,
                instructions=instructions,
            )
        except CompactionError as exc:
            self._notify_compaction(
                CompactionNotice(
                    phase="end",
                    reason=reason,
                    tokens_before=preparation.tokens_before,
                    error=str(exc) or type(exc).__name__,
                )
            )
            raise
        except Exception as exc:
            self._notify_compaction(
                CompactionNotice(
                    phase="end",
                    reason=reason,
                    tokens_before=preparation.tokens_before,
                    error=str(exc) or type(exc).__name__,
                )
            )
            raise CompactionError(str(exc)) from exc

        entry_id = self._ids.new_id()
        entry = compaction_entry(
            preparation,
            summary.text,
            entry_id=entry_id,
            read_files=summary.read_files,
            modified_files=summary.modified_files,
            reason=reason,
            timestamp=self._clock.now(),
        )
        # Same measure as `tokens_before`: conversation only, no prompt and no
        # tool specs. The entry must exist first because the number describes
        # the projection that contains it, and a written line cannot be fixed.
        tokens_after = conversation_tokens(project([*entries, entry]))
        await self._store.append(self.id, [replace(entry, tokens_after=tokens_after)])
        self._notify_compaction(
            CompactionNotice(
                phase="end",
                reason=reason,
                tokens_before=preparation.tokens_before,
                tokens_after=tokens_after,
                entry_id=entry_id,
            )
        )

        return CompactionResult(
            entry_id=entry_id,
            summary=summary.text,
            tokens_before=preparation.tokens_before,
            tokens_after=tokens_after,
        )

    def _notify_compaction(self, notice: CompactionNotice) -> None:
        """Tell every subscribed window what compaction is doing."""
        for listener in list(self._compaction_listeners):
            try:
                listener(notice)
            except Exception:
                logger.exception("compaction listener failed for session %s", self.id)


def _input_reason(stop_reason: RunStopReason) -> InputCloseReason | None:
    """Why a run's queue closes, in the queue's words; None means answered."""
    match stop_reason:
        case "completed":
            return None
        case "max_steps":
            return "max_steps"
        case "error":
            return "error"


def _model_on_path(path: Sequence[Entry]) -> str | None:
    """The newest `model_change`, if the session has one."""
    for entry in reversed(path):
        if isinstance(entry, ModelChangeEntry):
            return entry.model
    return None


def _level_on_path(path: Sequence[Entry]) -> ThinkingLevel | None:
    """The newest `thinking_level_change`, else None (no session override)."""
    for entry in reversed(path):
        if isinstance(entry, ThinkingLevelChangeEntry):
            return entry.level  # type: ignore[return-value]
    return None


def _usage_on_path(path: Sequence[Entry]) -> Usage:
    """Every answer's usage on this path, added up for a session total."""
    total = Usage()
    for entry in path:
        if isinstance(entry, MessageEntry) and isinstance(
            entry.message, AssistantMessage
        ):
            total = total + entry.message.usage
    return total


def _trailing_assistant_call(
    path: Sequence[Entry],
) -> tuple[MessageEntry, set[str]] | None:
    """The answer at the tail of a tool round, and the results already written.

    The scan skips only tool results that follow it directly. If any other entry
    is newest (`model_change`, a rename, a new question), the round is not the
    tail and must not be touched.
    """
    index = len(path) - 1
    recorded: set[str] = set()
    while index >= 0:
        entry = path[index]
        if not (
            isinstance(entry, MessageEntry)
            and isinstance(entry.message, ToolResultMessage)
        ):
            break
        recorded.add(entry.message.tool_call_id)
        index -= 1
    if index < 0:
        return None
    entry = path[index]
    if not (
        isinstance(entry, MessageEntry)
        and isinstance(entry.message, AssistantMessage)
        and entry.message.stop_reason == "tool_use"
        and entry.message.tool_calls
    ):
        return None
    return entry, recorded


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


def is_branch_point(entry: Entry) -> bool:
    """Whether `tree` may start below `entry`: a finished assistant answer."""
    return (
        isinstance(entry, MessageEntry)
        and isinstance(entry.message, AssistantMessage)
        and not entry.message.tool_calls
    )


def _require_branch_point(entry: Entry) -> None:
    if is_branch_point(entry):
        return
    if not isinstance(entry, MessageEntry) or not isinstance(
        entry.message, AssistantMessage
    ):
        kind = entry.message.role if isinstance(entry, MessageEntry) else entry.type
        what = "message" if isinstance(entry, MessageEntry) else "entry"
        raise NotABranchPoint(
            f"entry {entry.id} is a {kind} {what}; a tree starts below "
            "an assistant answer"
        )
    raise NotABranchPoint(
        f"entry {entry.id} is a tool call, not a finished answer; wait for "
        "the answer it leads to and call tree there"
    )


@dataclass(slots=True)
class _RunState:
    run_id: str
    usage: Usage = field(default_factory=Usage)
    messages: list[Message] = field(default_factory=list)
    last: AssistantMessage | None = None
    max_steps: bool = False
    tool_rounds: int = 0
    steps: int = 0
    recovered: bool = False
    final_error: str | None = None

    @property
    def output(self) -> str:
        return self.last.text if self.last is not None else ""


__all__ = [
    "AgentSession",
    "CompactionNotice",
    "CompactionPreview",
    "ContextStats",
    "INTERRUPTED_TOOL_RESULT",
    "NotABranchPoint",
    "NotRunning",
    "RunResult",
    "RunStopReason",
    "SessionBusy",
    "TreeResult",
    "UnknownInput",
    "is_branch_point",
]
