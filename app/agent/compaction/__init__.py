"""Compaction: find the cut, ask for a summary, build the entry that replaces it."""

from __future__ import annotations

from .branch import (
    BRANCH_SUMMARY_PREAMBLE,
    BRANCH_SUMMARY_PROMPT,
    BranchPreparation,
    collect_branch_entries,
    summarize_branch,
)
from .entries import CompactionResult, compaction_entry
from .errors import CompactionError, NothingToCompact, NothingToSummarize
from .prepare import Preparation, prepare
from .resources import FileOperations, collect_resources, format_file_operations
from .serialize import serialize_conversation
from .summarize import (
    SUMMARIZATION_SYSTEM_PROMPT,
    Summary,
    complete_summary,
    needs_recovery,
    summarize,
)

__all__ = [
    "BRANCH_SUMMARY_PREAMBLE",
    "BRANCH_SUMMARY_PROMPT",
    "SUMMARIZATION_SYSTEM_PROMPT",
    "BranchPreparation",
    "CompactionError",
    "CompactionResult",
    "FileOperations",
    "NothingToCompact",
    "NothingToSummarize",
    "Preparation",
    "Summary",
    "collect_branch_entries",
    "collect_resources",
    "compaction_entry",
    "complete_summary",
    "format_file_operations",
    "needs_recovery",
    "prepare",
    "serialize_conversation",
    "summarize",
    "summarize_branch",
]
