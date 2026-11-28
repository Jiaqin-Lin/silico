"""The clock every timestamp and duration is read from.

Time is a dependency, not an ambient fact: a lease expiry and an entry
timestamp must be controllable in a test, and must agree inside one process.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    """Wall time for stamps and expiry, plus a monotonic counter for duration."""

    def now(self) -> datetime: ...

    def monotonic_s(self) -> float: ...


class SystemClock:
    """The process clock: UTC wall time and a monotonic counter."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic_s(self) -> float:
        return time.monotonic()


SYSTEM_CLOCK: Clock = SystemClock()

__all__ = ["SYSTEM_CLOCK", "Clock", "SystemClock"]
