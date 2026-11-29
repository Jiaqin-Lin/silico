from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol

from app.core.messages import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Message,
)

if TYPE_CHECKING:
    from .lease import Lease

EntryKind = Literal[
    "system",
    "user",
    "assistant",
    "toolResult",
    "compactionSummary",
    "branchSummary",
]
EntryType = Literal[
    "message",
    "compaction",
    "branch_summary",
    "model_change",
    "thinking_level_change",
    "session_info",
    "context_edit",
]


class _Current:
    __slots__ = ()

    def __repr__(self) -> str:
        return "CURRENT"


CURRENT = _Current()
ParentRef = str | None | _Current


class SessionError(Exception):
    pass


class UnknownSession(SessionError):
    pass


class UnknownEntry(SessionError):
    pass


class EntryConflict(SessionError):
    pass


def same_message(left: Message, right: Message) -> bool:
    """Whether two messages say the same thing, ignoring when they were stamped."""
    if type(left) is not type(right):
        return False
    return left.model_dump(exclude={"timestamp"}) == right.model_dump(
        exclude={"timestamp"}
    )


@dataclass(frozen=True, slots=True)
class MessageEntry:
    """A message and the entry that links it into the transcript."""

    id: str
    parent_id: str | None
    timestamp: datetime
    message: Message
    type: Literal["message"] = "message"

    @classmethod
    def of(
        cls,
        message: Message,
        *,
        entry_id: str,
        parent_id: str | None = None,
        timestamp: datetime | None = None,
    ) -> MessageEntry:
        """Wrap a message as an entry under the id the caller already chose."""
        return cls(
            id=entry_id,
            parent_id=parent_id,
            timestamp=timestamp or datetime.now(UTC),
            message=message,
        )

    @property
    def kind(self) -> EntryKind:
        """The message role in the vocabulary the old stores still use."""
        return self.message.role  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class CompactionEntry:
    """A summary that replaces the turns before `first_kept_entry_id`."""

    id: str
    parent_id: str | None
    timestamp: datetime
    summary: str
    first_kept_entry_id: str
    tokens_before: int
    read_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    type: Literal["compaction"] = "compaction"

    @property
    def kind(self) -> EntryKind:
        """The message role this entry projects to."""
        return "compactionSummary"

    def to_message(self) -> CompactionSummaryMessage:
        """The message the model sees in place of the summarized turns."""
        return CompactionSummaryMessage(
            summary=self.summary,
            tokens_before=self.tokens_before,
            first_kept_entry_id=self.first_kept_entry_id,
            read_files=list(self.read_files),
            modified_files=list(self.modified_files),
            timestamp=self.timestamp,
        )


@dataclass(frozen=True, slots=True)
class BranchSummaryEntry:
    """A summary of the branch a `tree` call walked away from."""

    id: str
    parent_id: str | None
    timestamp: datetime
    summary: str
    from_id: str | None = None
    read_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    type: Literal["branch_summary"] = "branch_summary"

    @property
    def kind(self) -> EntryKind:
        """The message role this entry projects to."""
        return "branchSummary"

    def to_message(self) -> BranchSummaryMessage:
        """The message the model reads as the branch it came back from."""
        return BranchSummaryMessage(
            summary=self.summary,
            from_id=self.from_id,
            read_files=list(self.read_files),
            modified_files=list(self.modified_files),
            timestamp=self.timestamp,
        )


@dataclass(frozen=True, slots=True)
class ModelChangeEntry:
    """The model a session uses from this point on."""

    id: str
    parent_id: str | None
    timestamp: datetime
    model: str
    type: Literal["model_change"] = "model_change"


@dataclass(frozen=True, slots=True)
class ThinkingLevelChangeEntry:
    """The thinking level a session uses from this point on."""

    id: str
    parent_id: str | None
    timestamp: datetime
    level: str
    type: Literal["thinking_level_change"] = "thinking_level_change"


@dataclass(frozen=True, slots=True)
class SessionInfoEntry:
    """A rename; the newest one on the path wins."""

    id: str
    parent_id: str | None
    timestamp: datetime
    name: str
    type: Literal["session_info"] = "session_info"


@dataclass(frozen=True, slots=True)
class ContextEditEntry:
    """A marker that hides or replaces another entry in the model context."""

    id: str
    parent_id: str | None
    timestamp: datetime
    target_id: str
    replacement: None = None
    type: Literal["context_edit"] = "context_edit"


Entry = (
    MessageEntry
    | CompactionEntry
    | BranchSummaryEntry
    | ModelChangeEntry
    | ThinkingLevelChangeEntry
    | SessionInfoEntry
    | ContextEditEntry
)


def entry_payload(entry: Entry) -> dict[str, Any]:
    """An entry's own fields, without its type, id, parent, or timestamp."""
    match entry:
        case MessageEntry():
            return {"message": entry.message.model_dump(mode="json")}
        case CompactionEntry():
            return {
                "summary": entry.summary,
                "first_kept_entry_id": entry.first_kept_entry_id,
                "tokens_before": entry.tokens_before,
                "read_files": list(entry.read_files),
                "modified_files": list(entry.modified_files),
            }
        case BranchSummaryEntry():
            return {
                "summary": entry.summary,
                "from_id": entry.from_id,
                "read_files": list(entry.read_files),
                "modified_files": list(entry.modified_files),
            }
        case ModelChangeEntry():
            return {"model": entry.model}
        case ThinkingLevelChangeEntry():
            return {"level": entry.level}
        case SessionInfoEntry():
            return {"name": entry.name}
        case ContextEditEntry():
            return {"target_id": entry.target_id, "replacement": entry.replacement}


def same_entry(left: Entry, right: Entry) -> bool:
    """Whether two entries carry the same content, ignoring link and time."""
    if type(left) is not type(right):
        return False
    if isinstance(left, MessageEntry) and isinstance(right, MessageEntry):
        return same_message(left.message, right.message)
    return entry_payload(left) == entry_payload(right)


@dataclass(frozen=True, slots=True)
class SessionHeader:
    """The first line of a session file: what the file is and where it belongs."""

    id: str
    timestamp: datetime
    cwd: str
    agent: str
    version: Literal[1] = 1
    type: Literal["session"] = "session"


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    agent: str
    cwd: str = ""
    name: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    # Transitional: the Postgres store still keeps these two columns.
    model: str | None = None
    current_entry_id: str | None = None


class SessionStore(Protocol):
    async def ensure(
        self, session_id: str, *, agent: str, model: str | None = None
    ) -> SessionRecord: ...

    async def get(self, session_id: str) -> SessionRecord | None: ...

    async def append(
        self,
        session_id: str,
        entries: Sequence[Entry],
        *,
        parent_id: ParentRef = CURRENT,
        lease: Lease | None = None,
    ) -> list[Entry]: ...

    async def path(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]: ...

    async def messages(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Message]: ...

    async def get_entry(self, session_id: str, entry_id: str) -> Entry: ...

    async def all_entries(self, session_id: str) -> list[Entry]: ...

    async def move_to(
        self, session_id: str, entry_id: str | None, *, lease: Lease | None = None
    ) -> None: ...

    async def set_model(
        self, session_id: str, model: str | None, *, lease: Lease | None = None
    ) -> None: ...

    async def list(self, *, limit: int = 50) -> list[SessionRecord]: ...

    async def delete(self, session_id: str) -> None: ...
