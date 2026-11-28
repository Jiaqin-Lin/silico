"""Identifier generation, injected so a test can predict the ids it will write.

Ids are UUIDv7: the first 48 bits are milliseconds, so a set of ids sorts by
creation time without a separate column.
"""

from __future__ import annotations

import secrets
import time
from typing import Protocol

__all__ = ["DEFAULT_IDS", "IdSource", "Uuid7Ids", "id_time_ms", "new_id"]


class IdSource(Protocol):
    """Mints one identifier per call."""

    def new_id(self) -> str: ...


class Uuid7Ids:
    """UUIDv7 strings, time-ordered and unique without coordination."""

    def new_id(self) -> str:
        millis = time.time_ns() // 1_000_000
        random_part = secrets.token_bytes(10)
        raw = bytearray(millis.to_bytes(6, "big")) + bytearray(random_part)
        raw[6] = 0x70 | (random_part[0] & 0x0F)
        raw[8] = 0x80 | (random_part[2] & 0x3F)  # RFC 4122 variant
        hexed = raw.hex()
        return f"{hexed[:8]}-{hexed[8:12]}-{hexed[12:16]}-{hexed[16:20]}-{hexed[20:]}"


DEFAULT_IDS: IdSource = Uuid7Ids()


def new_id() -> str:
    """A fresh id from the default source, for records nobody injects into."""
    return DEFAULT_IDS.new_id()


def id_time_ms(identifier: str) -> int:
    """The creation time an id carries, in epoch milliseconds."""
    return int(identifier.replace("-", "")[:12], 16)
