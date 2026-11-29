"""Doubles the agent tests share: a scripted model, two tools, a config,
and a transcript that keeps itself in a dict instead of a database."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from app.agent.config import AgentConfig
from app.core.clock import SYSTEM_CLOCK, Clock
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Delta,
    Message,
    ModelError,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.core.tools import Tool, ToolContext, ToolRegistry, tool
from app.store import (
    CURRENT,
    BranchSummaryEntry,
    CompactionEntry,
    Entry,
    EntryConflict,
    EventBus,
    InputKind,
    InputReason,
    Lease,
    LeaseBusy,
    LeaseLost,
    LeaseStore,
    MessageEntry,
    ParentRef,
    QueuedInput,
    RunEvent,
    SessionRecord,
    UnknownEntry,
    UnknownSession,
    same_entry,
)
from app.store.projection import entry_message
from app.store.session_file import FileSessionStore


class FixedClock:
    """A clock the test moves by hand, for stamps and lease expiry."""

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
    """Predictable ids, so a test can name the row it is about to write."""

    def __init__(self, prefix: str = "id") -> None:
        self._prefix = prefix
        self._next = 0

    def new_id(self) -> str:
        self._next += 1
        return f"{self._prefix}-{self._next}"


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
    *, tools: tuple[str, ...] = ("echo",), max_steps: int = 4, **overrides: Any
) -> AgentConfig:
    return AgentConfig(
        name="test",
        system_prompt="You are a test agent.",
        tools=list(tools),
        max_steps=max_steps,
        **overrides,
    )


def make_payload(event_type: str = "run_started", **overrides: Any) -> dict[str, Any]:
    """各事件类型的最小合法 payload，测试按需覆盖字段。"""
    message = UserMessage(content="hi").model_dump(mode="json")
    payloads: dict[str, dict[str, Any]] = {
        "run_started": {
            "agent": "tester",
            "input": "hi",
            "request": {"system_prompt": "test", "model": "test", "tools": []},
            "current_entry_id": None,
        },
        "turn_start": {"step": 1},
        "message_start": {"step": 1, "message_id": "m1", "message": message},
        "message_delta": {
            "step": 1,
            "message_id": "m1",
            "kind": "text",
            "delta": "hi",
        },
        "message_end": {"step": 1, "message_id": "m1", "message": message},
        "tool_started": {
            "step": 1,
            "tool_call_id": "c1",
            "tool_name": "echo",
            "arguments": {},
        },
        "tool_finished": {
            "step": 1,
            "tool_call_id": "c1",
            "tool_name": "echo",
            "message_id": "m1",
            "is_error": False,
            "content": "hi",
            "duration_ms": 1.0,
        },
        "turn_end": {"step": 1, "stop_reason": "stop"},
        "queue_update": {
            "step": 1,
            "kind": "steering",
            "taken": 1,
            "pending": 0,
            "epoch": 1,
        },
        "run_finished": {
            "stop_reason": "completed",
            "output": "hi",
            "steps": 1,
            "usage": {},
            "duration_ms": 1.0,
        },
        "run_failed": {
            "error_message": "boom",
            "error": None,
            "steps": 1,
            "duration_ms": 1.0,
        },
        "run_cancelled": {
            "stop_reason": "aborted",
            "output": "hi",
            "steps": 1,
            "usage": {},
            "duration_ms": 1.0,
        },
    }
    data = dict(payloads[event_type])
    data.update(overrides)
    return data


def make_bus(events: list[RunEvent]) -> EventBus:
    bus = EventBus()

    async def record(event: RunEvent) -> None:
        events.append(event)

    bus.subscribe("*", record)
    return bus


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


def branch_row(message: BranchSummaryMessage, *, entry_id: str) -> BranchSummaryEntry:
    """A branch-summary entry built from the summary it projects to."""
    return BranchSummaryEntry(
        id=entry_id,
        parent_id=None,
        timestamp=message.timestamp,
        summary=message.summary,
        from_id=message.from_id,
        read_files=list(message.read_files),
        modified_files=list(message.modified_files),
    )


class InMemoryLeaseStore:
    """The lease table in a dict; expiry is judged by the injected clock."""

    def __init__(self, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._clock = clock
        self._leases: dict[str, Lease] = {}

    async def acquire(self, session_id: str, *, holder: str, ttl_s: float) -> Lease:
        current = self._leases.get(session_id)
        if current is not None and current.expires_at > self._clock.now():
            raise LeaseBusy(f"session {session_id} is held by {current.holder}")
        lease = Lease(
            session_id=session_id,
            holder=holder,
            epoch=1 if current is None else current.epoch + 1,
            expires_at=self._clock.now() + timedelta(seconds=ttl_s),
        )
        self._leases[session_id] = lease
        return lease

    async def renew(self, lease: Lease, *, ttl_s: float) -> Lease:
        if not await self.holds(lease):
            raise LeaseLost(f"lease {lease.epoch} on {lease.session_id} is gone")
        renewed = replace(
            lease, expires_at=self._clock.now() + timedelta(seconds=ttl_s)
        )
        self._leases[lease.session_id] = renewed
        return renewed

    async def release(self, lease: Lease) -> None:
        # The row stays and expires: the epoch must keep climbing, or a stale
        # holder could come back with an epoch the next holder also gets.
        current = self._leases.get(lease.session_id)
        if (
            current is not None
            and current.holder == lease.holder
            and current.epoch == lease.epoch
        ):
            self._leases[lease.session_id] = replace(
                current, expires_at=self._clock.now()
            )

    async def holds(self, lease: Lease) -> bool:
        current = self._leases.get(lease.session_id)
        return (
            current is not None
            and current.holder == lease.holder
            and current.epoch == lease.epoch
            and current.expires_at > self._clock.now()
        )

    async def live(self, session_id: str) -> Lease | None:
        current = self._leases.get(session_id)
        if current is None or current.expires_at <= self._clock.now():
            return None
        return current

    def current(self, session_id: str) -> Lease | None:
        return self._leases.get(session_id)


class InMemoryInputStore:
    """The queue table in a list, with the same lease/epoch rules."""

    def __init__(
        self,
        *,
        leases: InMemoryLeaseStore,
        clock: Clock = SYSTEM_CLOCK,
        ids: IdSource = DEFAULT_IDS,
    ) -> None:
        self._leases = leases
        self._clock = clock
        self._ids = ids
        self._items: list[QueuedInput] = []

    async def push(self, session_id: str, kind: InputKind, content: str) -> QueuedInput:
        lease = await self._live_lease(session_id)
        queued = QueuedInput(
            id=self._ids.new_id(),
            session_id=session_id,
            kind=kind,
            epoch=lease.epoch,
            content=content,
            enqueued_at=self._clock.now(),
        )
        self._items.append(queued)
        return queued

    async def take(
        self, session_id: str, kind: InputKind, *, epoch: int
    ) -> QueuedInput | None:
        for index, item in enumerate(self._items):
            if (
                item.session_id == session_id
                and item.kind == kind
                and item.epoch == epoch
                and item.status == "queued"
            ):
                taken = replace(item, taken_at=self._clock.now(), status="placed")
                self._items[index] = taken
                return taken
        return None

    async def pending(
        self, session_id: str, *, epoch: int | None = None
    ) -> list[QueuedInput]:
        return [
            item
            for item in self._items
            if item.session_id == session_id
            and item.status == "queued"
            and (epoch is None or item.epoch == epoch)
        ]

    async def get(self, session_id: str, input_id: str) -> QueuedInput | None:
        for item in self._items:
            if item.session_id == session_id and item.id == input_id:
                return item
        return None

    async def settle(
        self, session_id: str, *, epoch: int, reason: InputReason | None
    ) -> int:
        closed = reason if reason is not None else "run_ended"
        settled = 0
        for index, item in enumerate(self._items):
            if (
                item.session_id != session_id
                or item.epoch != epoch
                or item.status not in ("queued", "placed")
            ):
                continue
            answered = item.status == "placed" and reason is None
            reason_for_item = None if answered else closed
            self._items[index] = replace(
                item,
                status="done" if answered else "unanswered",
                reason=reason_for_item,
                settled_at=self._clock.now(),
            )
            settled += 1
        return settled

    async def abandon(self, session_id: str, *, epoch: int) -> int:
        abandoned = 0
        for index, item in enumerate(self._items):
            if (
                item.session_id != session_id
                or item.epoch >= epoch
                or item.status not in ("queued", "placed")
            ):
                continue
            self._items[index] = replace(
                item,
                status="unanswered",
                reason="aborted",
                settled_at=self._clock.now(),
            )
            abandoned += 1
        return abandoned

    async def _live_lease(self, session_id: str) -> Lease:
        lease = self._leases.current(session_id)
        if lease is None or lease.expires_at <= self._clock.now():
            raise LeaseLost(
                f"session {session_id} has no live run; the message was not queued"
            )
        return lease


# The second implementation of `SessionStore`, and the one every agent test
# uses. It holds the same rules as the Postgres store, in the plainest form:
# a pointer, a parent link, and the checks that keep a caller inside one
# session. `test_session_store.py` runs one body of assertions against both.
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
    tools: ToolRegistry | None = None,
    skills_root: Path | None = None,
    clock: Clock = SYSTEM_CLOCK,
    ids: IdSource = DEFAULT_IDS,
) -> object:
    """A session bound to one already-created record and one scripted model."""
    from app.agent.session import AgentSession

    return AgentSession(
        store=store,
        record=record,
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
    tools: ToolRegistry | None = None,
    clock: Clock = SYSTEM_CLOCK,
    ids: IdSource = DEFAULT_IDS,
    agent: str = "test",
    cwd: str | None = None,
) -> tuple[object, FakeLLM, FileSessionStore]:
    """Create a session in a fresh file store under `tmp_path`."""
    from app.agent.registry import SessionRegistry

    store = file_store(tmp_path / "sessions", clock=clock, ids=ids)
    llm = FakeLLM(replies)
    registry = SessionRegistry(
        store=store,
        stream_fn=llm,
        tools=tools or make_registry([]),
        clock=clock,
        ids=ids,
    )
    session = await registry.create(agent=agent, cwd=cwd or str(tmp_path))
    return session, llm, store


class InMemorySessionStore:
    def __init__(
        self, *, clock: Clock = SYSTEM_CLOCK, ids: IdSource = DEFAULT_IDS
    ) -> None:
        self.leases = InMemoryLeaseStore(clock=clock)
        self.inputs = InMemoryInputStore(leases=self.leases, clock=clock, ids=ids)
        self._sessions: dict[str, SessionRecord] = {}
        self._current: dict[str, str | None] = {}
        self._entries: dict[str, Entry] = {}
        self._owner: dict[str, str] = {}
        self._order: dict[str, int] = {}
        self._next_ord = 1
        self._clock = clock
        self._ids = ids
        self._leases: LeaseStore = self.leases

    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord:
        existing = self._sessions.get(session_id)
        if existing is not None:
            return existing
        record = SessionRecord(id=session_id, agent=agent)
        self._sessions[session_id] = record
        self._current[session_id] = None
        return record

    async def get(self, session_id: str) -> SessionRecord | None:
        return self._sessions.get(session_id)

    async def append(
        self,
        session_id: str,
        entries: Sequence[Entry],
        *,
        parent_id: ParentRef = CURRENT,
        lease: Lease | None = None,
    ) -> list[Entry]:
        record = self._require(session_id)
        await self._check_lease(lease)
        if len({entry.id for entry in entries}) != len(entries):
            raise ValueError("entry ids must be unique within one append")

        parent = self._current.get(session_id) if parent_id is CURRENT else parent_id
        if parent is not None:
            self._require_entry(session_id, parent)

        added: list[Entry] = []
        for entry in entries:
            existing = self._entries.get(entry.id)
            if existing is not None:
                if not self._belongs_to(session_id, existing):
                    raise UnknownEntry(
                        f"entry {entry.id} is not in session {session_id}"
                    )
                if not same_entry(existing, entry):
                    raise EntryConflict(
                        f"entry {entry.id} already exists with different content"
                    )
                parent = existing.id
                continue

            # A tool call owns its result: retrying the same result under a new
            # entry id must not write it twice.
            if isinstance(entry, MessageEntry) and isinstance(
                entry.message, ToolResultMessage
            ):
                result = entry.message
                prior = self._find_tool_result(session_id, result.tool_call_id)
                if prior is not None:
                    if not same_entry(prior, entry):
                        raise EntryConflict(
                            f"tool call {result.tool_call_id} already has a "
                            "different result"
                        )
                    parent = prior.id
                    continue

            stored = replace(entry, parent_id=parent, timestamp=self._clock.now())
            self._entries[stored.id] = stored
            self._owner[stored.id] = session_id
            self._order[stored.id] = self._next_ord
            self._next_ord += 1
            added.append(stored)
            parent = stored.id

        if added and parent != self._current.get(session_id):
            self._current[session_id] = parent
            self._sessions[session_id] = replace(record, updated_at=datetime.now(UTC))
        return added

    async def path(self, session_id: str, *, up_to: str | None = None) -> list[Entry]:
        self._require(session_id)
        cursor = self._current.get(session_id) if up_to is None else up_to
        path: list[Entry] = []
        seen: set[str] = set()
        while cursor is not None:
            entry = self._entries.get(cursor)
            if entry is None or not self._belongs_to(session_id, entry):
                raise UnknownEntry(f"entry {cursor} is not in session {session_id}")
            if entry.id in seen:
                raise UnknownEntry(f"entry {entry.id} is its own ancestor")
            seen.add(entry.id)
            path.append(entry)
            cursor = entry.parent_id
        path.reverse()
        return path

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]:
        return [
            message
            for entry in await self.path(session_id, up_to=up_to)
            if (message := entry_message(entry)) is not None
        ]

    async def get_entry(self, session_id: str, entry_id: str) -> Entry:
        self._require(session_id)
        return self._require_entry(session_id, entry_id)

    async def all_entries(self, session_id: str) -> list[Entry]:
        self._require(session_id)
        return sorted(
            (
                entry
                for entry in self._entries.values()
                if self._belongs_to(session_id, entry)
            ),
            key=lambda entry: self._order.get(entry.id, 0),
        )

    async def move_to(
        self, session_id: str, entry_id: str | None, *, lease: Lease | None = None
    ) -> None:
        await self._check_lease(lease)
        record = self._require(session_id)
        if entry_id is not None:
            self._require_entry(session_id, entry_id)
        self._current[session_id] = entry_id
        self._sessions[session_id] = replace(record, updated_at=datetime.now(UTC))

    async def set_model(
        self, session_id: str, model: str | None, *, lease: Lease | None = None
    ) -> None:
        # The model now lives on `model_change` entries; nothing to store here.
        await self._check_lease(lease)
        self._require(session_id)

    async def list(self, *, limit: int = 50) -> list[SessionRecord]:
        if limit <= 0:
            raise ValueError("limit must be positive")
        newest = sorted(
            self._sessions.values(), key=lambda record: record.updated_at, reverse=True
        )
        return newest[:limit]

    async def delete(self, session_id: str) -> None:
        record = self._sessions.pop(session_id, None)
        if record is None:
            return
        self._current.pop(session_id, None)
        removed = {
            entry_id
            for entry_id, entry in self._entries.items()
            if self._belongs_to(session_id, entry)
        }
        for entry_id in removed:
            self._entries.pop(entry_id, None)
            self._owner.pop(entry_id, None)
            self._order.pop(entry_id, None)

    async def _check_lease(self, lease: Lease | None) -> None:
        if lease is None:
            return
        if self._leases is None or not await self._leases.holds(lease):
            raise LeaseLost(
                f"lease {lease.epoch} on session {lease.session_id} is no longer "
                "live; the write was refused"
            )

    def _require(self, session_id: str) -> SessionRecord:
        record = self._sessions.get(session_id)
        if record is None:
            raise UnknownSession(f"no session with id {session_id}")
        return record

    def _require_entry(self, session_id: str, entry_id: str) -> Entry:
        entry = self._entries.get(entry_id)
        if entry is None or not self._belongs_to(session_id, entry):
            raise UnknownEntry(f"entry {entry_id} is not in session {session_id}")
        return entry

    def _belongs_to(self, session_id: str, entry: Entry) -> bool:
        return self._owner.get(entry.id) == session_id

    def _find_tool_result(self, session_id: str, tool_call_id: str) -> Entry | None:
        return next(
            (
                entry
                for entry in self._entries.values()
                if self._belongs_to(session_id, entry)
                and isinstance(entry, MessageEntry)
                and isinstance(entry.message, ToolResultMessage)
                and entry.message.tool_call_id == tool_call_id
            ),
            None,
        )


__all__ = ["InMemorySessionStore", "file_store", "new_session", "session_for"]
