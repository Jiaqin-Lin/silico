"""Failures of the compaction stage."""

from __future__ import annotations


class CompactionError(Exception):
    """A summary could not be produced or stored."""


class NothingToCompact(CompactionError):
    """The session fits in the kept window, so there is nothing to cut."""


__all__ = ["CompactionError", "NothingToCompact"]
