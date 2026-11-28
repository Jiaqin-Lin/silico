from __future__ import annotations

from app.core.messages import CompactionSummaryMessage, Message

from .session import Entry


def project_entries(entries: list[Entry]) -> list[Entry]:
    """Fold the newest summary over the entries it replaced, keeping the rest."""
    for summary_at in range(len(entries) - 1, -1, -1):
        summary = entries[summary_at].message
        if isinstance(summary, CompactionSummaryMessage):
            break
    else:
        return entries

    kept_at = next(
        (
            index
            for index in range(summary_at)
            if entries[index].id == summary.first_kept_entry_id
        ),
        summary_at,
    )
    return [
        entries[summary_at],
        *entries[kept_at:summary_at],
        *entries[summary_at + 1 :],
    ]


def project(entries: list[Entry]) -> list[Message]:
    """The messages a model sees for this path, after compaction."""
    return [entry.message for entry in project_entries(entries)]
