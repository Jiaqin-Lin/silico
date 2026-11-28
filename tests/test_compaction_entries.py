"""The entry that stands in for the summarized turns."""

from __future__ import annotations

from app.agent.compaction import Preparation, compaction_entry
from app.core.messages import CompactionSummaryMessage, UserMessage
from tests.helpers import SUMMARY


def test_the_summary_entry_carries_the_cut_and_the_size() -> None:
    preparation = Preparation(
        messages=[UserMessage(content="old question")],
        first_kept_entry_id="u7",
        previous_summary=None,
        tokens_before=4210,
    )

    message = compaction_entry(preparation, SUMMARY)

    assert isinstance(message, CompactionSummaryMessage)
    assert message.summary == SUMMARY
    assert message.tokens_before == 4210
    assert message.first_kept_entry_id == "u7"
