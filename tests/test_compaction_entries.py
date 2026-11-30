"""The entry that stands in for the summarized turns."""

from __future__ import annotations

from app.agent.compaction import Preparation, compaction_entry
from app.core.messages import TextContent, UserMessage
from app.store import CompactionEntry
from tests.helpers import SUMMARY


def test_the_summary_entry_carries_the_cut_and_the_size() -> None:
    preparation = Preparation(
        messages=[UserMessage(content=[TextContent(text="old question")])],
        first_kept_entry_id="u7",
        previous_summary=None,
        tokens_before=4210,
    )

    entry = compaction_entry(preparation, SUMMARY, entry_id="c1")

    assert isinstance(entry, CompactionEntry)
    assert entry.summary == SUMMARY
    assert entry.tokens_before == 4210
    assert entry.first_kept_entry_id == "u7"
