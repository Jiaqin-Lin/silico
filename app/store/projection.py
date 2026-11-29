from __future__ import annotations

from app.core.messages import Message

from .session import (
    BranchSummaryEntry,
    CompactionEntry,
    ContextEditEntry,
    Entry,
    MessageEntry,
    ModelChangeEntry,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
)


def project_entries(entries: list[Entry]) -> list[Entry]:
    """Fold the newest summary over the entries it replaced, then apply edits."""
    for summary_at in range(len(entries) - 1, -1, -1):
        summary = entries[summary_at]
        if isinstance(summary, CompactionEntry):
            break
    else:
        return _apply_context_edits(entries)

    kept_at = next(
        (
            index
            for index in range(summary_at)
            if entries[index].id == summary.first_kept_entry_id
        ),
        summary_at,
    )
    folded = [
        entries[summary_at],
        *entries[kept_at:summary_at],
        *entries[summary_at + 1 :],
    ]
    return _apply_context_edits(folded)


def _apply_context_edits(entries: list[Entry]) -> list[Entry]:
    hidden = {
        entry.target_id
        for entry in entries
        if isinstance(entry, ContextEditEntry) and entry.replacement is None
    }
    if not hidden:
        return entries
    return [
        entry
        for entry in entries
        if not (isinstance(entry, MessageEntry) and entry.id in hidden)
    ]


def entry_message(entry: Entry) -> Message | None:
    """The message an entry projects to, or None when it is context metadata."""
    match entry:
        case MessageEntry():
            return entry.message
        case CompactionEntry():
            return entry.to_message()
        case BranchSummaryEntry():
            return entry.to_message()
        case (
            ContextEditEntry()
            | ModelChangeEntry()
            | ThinkingLevelChangeEntry()
            | SessionInfoEntry()
        ):
            return None


def project(entries: list[Entry]) -> list[Message]:
    """The messages a model sees for this path, after compaction and edits."""
    return [
        message
        for entry in project_entries(entries)
        if (message := entry_message(entry)) is not None
    ]


__all__ = ["entry_message", "project", "project_entries"]
