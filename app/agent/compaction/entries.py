"""The compaction entry: what the model sees in place of the dropped turns."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.store.session import CompactionEntry, CompactionReason

from .prepare import Preparation


@dataclass(frozen=True, slots=True)
class CompactionResult:
    entry_id: str
    summary: str
    tokens_before: int
    tokens_after: int


def compaction_entry(
    preparation: Preparation,
    summary: str,
    *,
    entry_id: str,
    read_files: Sequence[str] = (),
    modified_files: Sequence[str] = (),
    reason: CompactionReason | None = None,
    tokens_after: int | None = None,
    timestamp: datetime | None = None,
) -> CompactionEntry:
    """The entry that replaces the summarized turns in the model context."""
    return CompactionEntry(
        id=entry_id,
        parent_id=None,
        timestamp=timestamp or datetime.now(UTC),
        summary=summary,
        tokens_before=preparation.tokens_before,
        tokens_after=tokens_after,
        reason=reason,
        first_kept_entry_id=preparation.first_kept_entry_id,
        read_files=list(read_files),
        modified_files=list(modified_files),
    )


__all__ = ["CompactionResult", "compaction_entry"]
