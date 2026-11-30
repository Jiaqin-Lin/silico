"""Doubles the agent tests share: a scripted model, two tools, a config,
and file stores under the test's temporary directory."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.agent.config import AgentConfig
from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.llm import ModelCatalog, StreamOptions
from app.core.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    Delta,
    Message,
    ModelError,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    Usage,
)
from app.core.tools import Tool, ToolContext, ToolRegistry, tool
from app.store import (
    CompactionEntry,
    MessageEntry,
    SessionRecord,
)
from app.store.session_file import FileSessionStore


class FixedClock:
    """A clock the test moves by hand, for stamps and elapsed time."""

    def __init__(self, moment: datetime | None = None) -> None:
        self.moment = moment or datetime(2024, 1, 1, 12, 0, tzinfo=UTC)
        self._monotonic = 0.0

    def now(self) -> datetime:
        return self.moment

    def monotonic_s(self) -> float:
        return self._monotonic

    def advance(self, seconds: float) -> None:
        self.moment = self.moment + timedelta(seconds=seconds)
        self._monotonic += seconds


class SequenceIds:
    """Predictable ids, so a test can name the entry it is about to write."""

    def __init__(self, prefix: str = "id") -> None:
        self._prefix = prefix
        self._next = 0

    def new_id(self) -> str:
        self._next += 1
        return f"{self._prefix}-{self._next}"


def request_options(model: str) -> Callable[[], Awaitable[StreamOptions]]:
    """A request-options hook that names `model` on every request."""

    async def options() -> StreamOptions:
        return StreamOptions(model=model)

    return options


def make_registry(recorder: list[dict[str, Any]]) -> ToolRegistry:
    class EchoArgs(BaseModel):
        text: str

    @tool(EchoArgs, name="echo", description="Echo text", timeout_s=5.0)
    def echo(args: EchoArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "echo", "text": args.text})
        return f"echo: {args.text}"

    class OtherArgs(BaseModel):
        text: str = ""

    @tool(OtherArgs, name="other", description="Another tool", timeout_s=5.0)
    def other(args: OtherArgs, ctx: ToolContext) -> str:
        recorder.append({"tool": "other", "text": args.text})
        return "other"

    return ToolRegistry([echo, other])


def make_tools(recorder: list[dict[str, Any]]) -> list[Tool]:
    """The two tools as a plain list, for callers that take tools, not a registry."""
    registry = make_registry(recorder)
    return registry.select(registry.names())


def declared_registry() -> ToolRegistry:
    """Two tools that declare which files they read and change."""

    class PathArgs(BaseModel):
        path: str

    @tool(
        PathArgs,
        name="look",
        description="Look at a file",
        timeout_s=1.0,
        resources=lambda args: ([args.path], []),
    )
    def look(args: PathArgs, ctx: ToolContext) -> str:
        return "seen"

    @tool(
        PathArgs,
        name="change",
        description="Change a file",
        timeout_s=1.0,
        resources=lambda args: ([], [args.path]),
    )
    def change(args: PathArgs, ctx: ToolContext) -> str:
        return "changed"

    return ToolRegistry([look, change])


def make_config(
    *,
    tools: tuple[str, ...] = ("echo",),
    max_steps: int = 4,
    agent_id: str = "test",
    name: str = "test",
    **overrides: Any,
) -> AgentConfig:
    return AgentConfig(
        id=agent_id,
        name=name,
        system_prompt="You are a test agent.",
        tools=list(tools),
        max_steps=max_steps,
        **overrides,
    )


class FakeLLM:
    """Answers with the replies it was given, in order, and keeps the requests."""

    model = "fake-model"

    def __init__(self, replies: list[AssistantMessage]) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def __call__(
        self,
        request: Any,
        *,
        on_delta: Any = None,
    ) -> AssistantMessage:
        self.requests.append(
            {
                "messages": list(request.messages),
                "tools": None if request.tools is None else list(request.tools),
                "model": request.options.model,
                "temperature": request.options.temperature,
                "max_tokens": request.options.max_tokens,
                "thinking_level": request.options.thinking_level,
                "on_delta": on_delta,
            }
        )
        if not self._replies:
            raise AssertionError("FakeLLM ran out of replies")
        return self._replies.pop(0)


class StreamingFakeLLM(FakeLLM):
    """Reports deltas the way the real client does, before returning."""

    def __init__(self, replies: list[AssistantMessage], deltas: list[Delta]) -> None:
        super().__init__(replies)
        self._deltas = deltas

    async def __call__(self, request, *, on_delta=None):  # type: ignore[no-untyped-def]
        for delta in self._deltas:
            result = on_delta(delta)
            if asyncio.iscoroutine(result):
                await result
        return await super().__call__(request)


class GatedLLM(FakeLLM):
    """Holds the first request until the test lets it go."""

    def __init__(
        self,
        replies: list[AssistantMessage],
        started: asyncio.Event,
        release: asyncio.Event,
    ) -> None:
        super().__init__(replies)
        self.started = started
        self._release = release
        self._gated = False

    async def __call__(self, request, *, on_delta=None):  # type: ignore[no-untyped-def]
        if not self._gated:
            self._gated = True
            self.started.set()
            await self._release.wait()
        return await super().__call__(request, on_delta=on_delta)


def assistant(
    *content: TextContent | ThinkingContent | ToolCallContent,
    stop_reason: str = "stop",
    usage: Usage | None = None,
    error_message: str | None = None,
    error: ModelError | None = None,
) -> AssistantMessage:
    return AssistantMessage(
        content=list(content),
        model="fake",
        stop_reason=stop_reason,
        usage=usage or Usage(),
        error_message=error_message,
        error=error,
    )


def entries(*messages: Message, ids: Sequence[str] | None = None) -> list[MessageEntry]:
    """Wrap messages as entries, keeping the ids a test wants to name."""
    assigned = (
        list(ids) if ids is not None else [DEFAULT_IDS.new_id() for _ in messages]
    )
    if len(assigned) != len(messages):
        raise ValueError("give one id per message")
    return [
        MessageEntry.of(message, entry_id=entry_id)
        for entry_id, message in zip(assigned, messages, strict=True)
    ]


def sequence_timestamp() -> datetime:
    """A timestamp for entries a test builds outside a store."""
    return datetime(2024, 1, 1, 12, 0, tzinfo=UTC)


def compaction_row(
    message: CompactionSummaryMessage, *, entry_id: str
) -> CompactionEntry:
    """A compaction entry built from the summary it projects to."""
    return CompactionEntry(
        id=entry_id,
        parent_id=None,
        timestamp=message.timestamp,
        summary=message.summary,
        first_kept_entry_id=message.first_kept_entry_id,
        tokens_before=message.tokens_before,
        read_files=list(message.read_files),
        modified_files=list(message.modified_files),
    )


def file_store(
    root: Path, *, clock: Clock = SYSTEM_CLOCK, ids: IdSource = DEFAULT_IDS
) -> FileSessionStore:
    """A file store rooted inside a test's temporary directory."""
    return FileSessionStore(root, clock=clock, ids=ids)


def session_for(
    store: FileSessionStore,
    record: SessionRecord,
    llm: FakeLLM,
    *,
    config: AgentConfig | None = None,
    tools: ToolRegistry | None = None,
    models: ModelCatalog | None = None,
    skills_root: Path | None = None,
    clock: Clock = SYSTEM_CLOCK,
    ids: IdSource = DEFAULT_IDS,
) -> object:
    """A session bound to one already-created record and one scripted model."""
    from app.agent.session import AgentSession

    return AgentSession(
        store=store,
        record=record,
        agent=config or make_config(agent_id=record.agent),
        models=models,
        stream_fn=llm,
        tools=tools or make_registry([]),
        skills_root=skills_root,
        clock=clock,
        ids=ids,
    )


async def new_session(
    tmp_path: Path,
    replies: list[AssistantMessage],
    *,
    config: AgentConfig | None = None,
    tools: ToolRegistry | None = None,
    models: ModelCatalog | None = None,
    clock: Clock = SYSTEM_CLOCK,
    ids: IdSource = DEFAULT_IDS,
    cwd: str | None = None,
) -> tuple[object, FakeLLM, FileSessionStore]:
    """Create a session in a fresh file store under `tmp_path`."""
    from app.agent.catalog import AgentCatalog
    from app.agent.registry import SessionRegistry

    selected = config or make_config()
    store = file_store(tmp_path / "sessions", clock=clock, ids=ids)
    llm = FakeLLM(replies)
    registry = SessionRegistry(
        store=store,
        agents=AgentCatalog([selected]),
        stream_fn=llm,
        tools=tools or make_registry([]),
        models=models,
        clock=clock,
        ids=ids,
    )
    session = await registry.create(agent_id=selected.id, cwd=cwd or str(tmp_path))
    return session, llm, store


__all__ = ["file_store", "new_session", "session_for"]
