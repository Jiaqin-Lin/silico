"""Failures of the compaction stage."""

from __future__ import annotations


class CompactionError(Exception):
    """A summary could not be produced or stored."""


class NothingToCompact(CompactionError):
    """The session fits in the kept window, so there is nothing to cut."""


class NothingToSummarize(CompactionError):
    """A tree asked for a branch summary while leaving no branch behind."""


__all__ = ["CompactionError", "NothingToCompact", "NothingToSummarize"]
