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
    total_bytes: int
    output_lines: int
    output_bytes: int
    last_line_partial: bool
    first_line_exceeds_limit: bool
    max_lines: int
    max_bytes: int


def truncate_head(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> Truncation:
    lines = _lines(content)
    total_bytes = len(content.encode("utf-8"))
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return _unchanged(content, total_lines, total_bytes, max_lines, max_bytes)

    first_line_bytes = len(lines[0].encode("utf-8"))
    if first_line_bytes > max_bytes:
        return Truncation(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=0,
            output_bytes=0,
            last_line_partial=False,
            first_line_exceeds_limit=True,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    kept: list[str] = []
    used = 0
    truncated_by: Literal["lines", "bytes"] = "lines"
    for line in lines:
        if len(kept) >= max_lines:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + line_bytes > max_bytes:
            truncated_by = "bytes"
            break
        kept.append(line)
        used += line_bytes

    if len(kept) >= max_lines and used <= max_bytes:
        truncated_by = "lines"

    return _result(
        "\n".join(kept),
        truncated_by,
        total_lines,
        total_bytes,
        last_line_partial=False,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def truncate_tail(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> Truncation:
    lines = _lines(content)
    total_bytes = len(content.encode("utf-8"))
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return _unchanged(content, total_lines, total_bytes, max_lines, max_bytes)

    kept: list[str] = []
    used = 0
    truncated_by: Literal["lines", "bytes"] = "lines"
    last_line_partial = False

    for line in reversed(lines):
        if len(kept) >= max_lines:
            break
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + line_bytes > max_bytes:
            truncated_by = "bytes"
            remaining = max_bytes - used - (1 if kept else 0)
            only_blank_after = all(_is_blank(item) for item in kept)
            if only_blank_after and not _is_blank(line) and remaining > 0:
                kept.insert(0, _tail_bytes(line, remaining))
                last_line_partial = True
            break
        kept.insert(0, line)
        used += line_bytes

    if len(kept) >= max_lines and used <= max_bytes:
        truncated_by = "lines"

    return _result(
        "\n".join(kept),
        truncated_by,
        total_lines,
        total_bytes,
        last_line_partial=last_line_partial,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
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


def _unchanged(
    content: str, total_lines: int, total_bytes: int, max_lines: int, max_bytes: int
) -> Truncation:
    return Truncation(
        content=content,
        truncated=False,
        truncated_by=None,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=total_lines,
        output_bytes=total_bytes,
        last_line_partial=False,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def _result(
    content: str,
    truncated_by: Literal["lines", "bytes"],
    total_lines: int,
    total_bytes: int,
    *,
    last_line_partial: bool,
    first_line_exceeds_limit: bool,
    max_lines: int,
    max_bytes: int,
) -> Truncation:
    return Truncation(
        content=content,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(content.split("\n")) if content else 0,
        output_bytes=len(content.encode("utf-8")),
        last_line_partial=last_line_partial,
        first_line_exceeds_limit=first_line_exceeds_limit,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_LINES",
    "Truncation",
    "format_size",
    "truncate_head",
    "truncate_tail",
]
