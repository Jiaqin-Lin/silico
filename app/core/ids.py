from __future__ import annotations

import secrets
import time
from datetime import UTC, datetime

__all__ = ["id_created_at", "id_time_ms", "new_id"]


def new_id() -> str:
    millis = time.time_ns() // 1_000_000
    random_part = secrets.token_bytes(10)
    raw = bytearray(millis.to_bytes(6, "big")) + bytearray(random_part)
    raw[6] = 0x70 | (random_part[0] & 0x0F)
    raw[8] = 0x80 | (random_part[2] & 0x3F)  # RFC 4122 variant
    hexed = raw.hex()
    return f"{hexed[:8]}-{hexed[8:12]}-{hexed[12:16]}-{hexed[16:20]}-{hexed[20:]}"


def id_time_ms(identifier: str) -> int:
    return int(identifier.replace("-", "")[:12], 16)


def id_created_at(identifier: str) -> datetime:
    return datetime.fromtimestamp(id_time_ms(identifier) / 1000, tz=UTC)
