"""The compaction entry: what the model sees in place of the dropped turns."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.core.messages import CompactionSummaryMessage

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
    read_files: Sequence[str] = (),
    modified_files: Sequence[str] = (),
) -> CompactionSummaryMessage:
    """The message that replaces the summarized turns in the model context."""
    return CompactionSummaryMessage(
        summary=summary,
        tokens_before=preparation.tokens_before,
        first_kept_entry_id=preparation.first_kept_entry_id,
        read_files=list(read_files),
        modified_files=list(modified_files),
    )


__all__ = ["CompactionResult", "compaction_entry"]
