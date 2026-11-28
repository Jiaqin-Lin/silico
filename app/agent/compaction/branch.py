"""What a fork leaves behind: the entries between the old leaf and the join.

The branch being left is the part of the current path the target path does not
contain. Collecting it is pure path arithmetic; the summary over it is the
caller's decision (`fork(..., summarize=True)`) and lives in the next stage.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.store import Entry


@dataclass(frozen=True, slots=True)
class BranchPreparation:
    entries: list[Entry]
    common_ancestor_id: str | None


def collect_branch_entries(
    current_path: list[Entry], target_path: list[Entry]
) -> BranchPreparation:
    """Entries on the current path that the target path does not share, oldest first."""
    current_ids = {entry.id for entry in current_path}
    target_ids = {entry.id for entry in target_path}
    common_ancestor_id = next(
        (entry.id for entry in reversed(target_path) if entry.id in current_ids),
        None,
    )
    return BranchPreparation(
        entries=[entry for entry in current_path if entry.id not in target_ids],
        common_ancestor_id=common_ancestor_id,
    )


__all__ = ["BranchPreparation", "collect_branch_entries"]
