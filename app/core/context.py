"""What a call may know about the session and workspace it serves."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(slots=True, frozen=True)
class ToolContext:
    """The session and workspace a tool or workflow node serves."""

    session_id: str = ""
    cwd: Path | None = None


__all__ = ["ToolContext"]
