"""The usage totals the window reads, including the cache hit rate."""

from __future__ import annotations

from app.core.messages import Usage


def test_cache_hit_rate_counts_reads_against_every_input_token() -> None:
    usage = Usage(
        input_tokens=60,
        cache_read_tokens=30,
        cache_write_tokens=10,
    )

    # A write is a miss: the denominator is uncached + read + written input.
    assert usage.cache_hit_rate == 0.3


def test_cache_hit_rate_is_none_without_input_tokens() -> None:
    assert Usage().cache_hit_rate is None
