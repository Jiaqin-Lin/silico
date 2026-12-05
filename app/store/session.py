from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from app.core.messages import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Message,
)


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


CompactionReason = Literal["manual", "threshold", "overflow"]


@dataclass(frozen=True, slots=True)
class CompactionEntry:
    """A summary that replaces the turns before `first_kept_entry_id`.

    `reason` and `tokens_after` are for whoever reads the file: files written
    before they existed load them as None, and the model never sees them. Both
    token counts cover the conversation only -- no system prompt, no tool
    definitions -- and both are estimates, not provider usage.
    """

    id: str
    parent_id: str | None
    timestamp: datetime
    summary: str
    first_kept_entry_id: str
    tokens_before: int
    tokens_after: int | None = None
    reason: CompactionReason | None = None
    read_files: list[str] = field(default_factory=list)
    modified_files: list[str] = field(default_factory=list)
    type: Literal["compaction"] = "compaction"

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
                "tokens_after": entry.tokens_after,
                "reason": entry.reason,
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
    version: Literal[1, 2, 3] = 3
    type: Literal["session"] = "session"


@dataclass(frozen=True, slots=True)
class SessionRecord:
    id: str
    agent: str
    cwd: str = ""
    name: str | None = None
    first_user_text: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class SessionReader(Protocol):
    """A transcript as a caller outside the agent layer may see it.

    Only reads: appending, moving a leaf and deleting a file all have to happen
    under the run lock and through the one session object that owns the file.
    """

    async def find(self, *, cwd: str, session_id: str) -> SessionRecord | None: ...

    async def path(
        self, session_id: str, *, up_to: str | None = None
    ) -> list[Entry]: ...

    async def leaf(self, session_id: str) -> str | None: ...

    async def get_entry(self, session_id: str, entry_id: str) -> Entry: ...

    async def list(
        self, *, cwd: str, agent: str | None = None, limit: int = 50
    ) -> list[SessionRecord]:
        """This workspace's sessions, narrowed to one agent when `agent` is given."""
        ...

    async def workspaces(self, *, agent: str | None = None) -> list[str]:
        """Every workspace that has a session file, narrowed to one agent."""
        ...


class SessionStore(SessionReader, Protocol):
    """One append-only transcript per session, with every way it can change."""

    async def create(self, *, agent: str, cwd: str) -> SessionRecord: ...

    async def append(
        self, session_id: str, entries: Sequence[Entry]
    ) -> list[Entry]: ...

    async def set_leaf(self, session_id: str, entry_id: str | None) -> None: ...

    async def delete(self, *, cwd: str, session_id: str) -> None: ...

    async def close(self) -> None: ...
