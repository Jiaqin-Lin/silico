"""Head/tail truncation for tool output.

Two independent limits apply and whichever is hit first wins: 2000 lines and
50KB. Output never ends with half a line, except tail truncation of a single
over-long last line, where the tail of that line is still more useful than a
screen of blank lines.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

DEFAULT_MAX_LINES = 2000
DEFAULT_MAX_BYTES = 50 * 1024

TruncatedBy = Literal["lines", "bytes", None]


@dataclass(frozen=True, slots=True)
class Truncation:
    content: str
    truncated: bool
    truncated_by: TruncatedBy
    total_lines: int
    output_lines: int
    first_line_exceeds_limit: bool


def truncate_head(content: str) -> Truncation:
    lines = _lines(content)
    total_bytes = len(content.encode("utf-8"))
    total_lines = len(lines)

    if total_lines <= DEFAULT_MAX_LINES and total_bytes <= DEFAULT_MAX_BYTES:
        return _unchanged(content, total_lines)

    first_line_bytes = len(lines[0].encode("utf-8"))
    if first_line_bytes > DEFAULT_MAX_BYTES:
        return Truncation(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_lines=total_lines,
            output_lines=0,
            first_line_exceeds_limit=True,
        )

    kept: list[str] = []
    used = 0
    truncated_by: Literal["lines", "bytes"] = "lines"
    for line in lines:
        if len(kept) >= DEFAULT_MAX_LINES:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + line_bytes > DEFAULT_MAX_BYTES:
            truncated_by = "bytes"
            break
        kept.append(line)
        used += line_bytes

    if len(kept) >= DEFAULT_MAX_LINES and used <= DEFAULT_MAX_BYTES:
        truncated_by = "lines"

    return _result(
        "\n".join(kept),
        truncated_by,
        total_lines,
        first_line_exceeds_limit=False,
    )


def truncate_tail(content: str) -> Truncation:
    lines = _lines(content)
    total_bytes = len(content.encode("utf-8"))
    total_lines = len(lines)

    if total_lines <= DEFAULT_MAX_LINES and total_bytes <= DEFAULT_MAX_BYTES:
        return _unchanged(content, total_lines)

    kept: list[str] = []
    used = 0
    truncated_by: Literal["lines", "bytes"] = "lines"

    for line in reversed(lines):
        if len(kept) >= DEFAULT_MAX_LINES:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + line_bytes > DEFAULT_MAX_BYTES:
            truncated_by = "bytes"
            remaining = DEFAULT_MAX_BYTES - used - (1 if kept else 0)
            only_blank_after = all(_is_blank(item) for item in kept)
            if only_blank_after and not _is_blank(line) and remaining > 0:
                kept.insert(0, _tail_bytes(line, remaining))
            break
        kept.insert(0, line)
        used += line_bytes

    if len(kept) >= DEFAULT_MAX_LINES and used <= DEFAULT_MAX_BYTES:
        truncated_by = "lines"

    return _result(
        "\n".join(kept),
        truncated_by,
        total_lines,
        first_line_exceeds_limit=False,
    )


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def _lines(content: str) -> list[str]:
    if not content:
        return []
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    return lines


def _is_blank(line: str) -> bool:
    return not line.strip()


def _tail_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    start = len(encoded) - max_bytes
    while start < len(encoded) and (encoded[start] & 0xC0) == 0x80:
        start += 1
    return encoded[start:].decode("utf-8", errors="ignore")


def _unchanged(content: str, total_lines: int) -> Truncation:
    return Truncation(
        content=content,
        truncated=False,
        truncated_by=None,
        total_lines=total_lines,
        output_lines=total_lines,
        first_line_exceeds_limit=False,
    )


def _result(
    content: str,
    truncated_by: Literal["lines", "bytes"],
    total_lines: int,
    *,
    first_line_exceeds_limit: bool,
) -> Truncation:
    return Truncation(
        content=content,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        output_lines=len(content.split("\n")) if content else 0,
        first_line_exceeds_limit=first_line_exceeds_limit,
    )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_LINES",
    "Truncation",
    "format_size",
    "truncate_head",
    "truncate_tail",
]
