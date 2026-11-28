"""Compaction: find the cut, ask for a summary, build the entry that replaces it."""

from __future__ import annotations

from .branch import BranchPreparation, collect_branch_entries
from .entries import CompactionResult, compaction_entry
from .errors import CompactionError, NothingToCompact
from .prepare import Preparation, prepare
from .summarize import needs_recovery, summarize

__all__ = [
    "BranchPreparation",
    "CompactionError",
    "CompactionResult",
    "NothingToCompact",
    "Preparation",
    "collect_branch_entries",
    "compaction_entry",
    "needs_recovery",
    "prepare",
    "summarize",
]
