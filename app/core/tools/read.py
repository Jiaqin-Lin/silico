from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field

from .registry import ToolContext, tool

MAX_READ_LINES = 2000
MAX_READ_BYTES = 50 * 1024


class ReadArgs(BaseModel):
    path: str = Field(description="Path to the file to read (relative or absolute)")
    offset: int | None = Field(
        default=None,
        ge=1,
        description="Line number to start reading from (1-indexed)",
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of lines to read",
    )


@tool(
    ReadArgs,
    name="read",
    description=(
        "Read the contents of a text file. Output is truncated to "
        f"{MAX_READ_LINES} lines or {MAX_READ_BYTES // 1024}KB, whichever is hit "
        "first. Use offset/limit for large files. When you need the full file, "
        "continue with offset until complete."
    ),
    timeout_s=30.0,
    max_output_chars=MAX_READ_BYTES + 1024,
)
def read_tool(args: ReadArgs, ctx: ToolContext) -> str:
    path = _resolve(args.path)
    if not path.exists():
        raise ValueError(f"file not found: {path}")
    if not path.is_file():
        raise ValueError(f"not a file: {path}")

    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"file is not valid UTF-8 text: {path}") from exc
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc

    lines = content.split("\n")
    total_lines = len(lines)
    if total_lines == 0:
        return ""

    start = (args.offset or 1) - 1
    if start >= total_lines:
        raise ValueError(
            f"offset {args.offset} is beyond end of file ({total_lines} lines total)"
        )

    end = total_lines if args.limit is None else min(start + args.limit, total_lines)
    selected = lines[start:end]
    start_display = start + 1

    if len(selected[0].encode("utf-8")) > MAX_READ_BYTES:
        size = format_size(len(selected[0].encode("utf-8")))
        return (
            f"[Line {start_display} is {size}, exceeds "
            f"{format_size(MAX_READ_BYTES)} limit.]"
        )

    output, output_lines, truncated_by = _truncate_head(selected)
    if truncated_by is not None:
        end_display = start_display + output_lines - 1
        next_offset = end_display + 1
        if truncated_by == "lines":
            notice = (
                f"[Showing lines {start_display}-{end_display} of {total_lines}. "
                f"Use offset={next_offset} to continue.]"
            )
        else:
            notice = (
                f"[Showing lines {start_display}-{end_display} of {total_lines} "
                f"({format_size(MAX_READ_BYTES)} limit). "
                f"Use offset={next_offset} to continue.]"
            )
        return f"{output}\n\n{notice}" if output else notice

    if end < total_lines:
        remaining = total_lines - end
        return (
            f"{output}\n\n[{remaining} more lines in file. "
            f"Use offset={end + 1} to continue.]"
        )
    return output


def _resolve(raw: str) -> Path:
    raw = raw.strip()
    if raw.startswith("@"):
        raw = raw[1:]
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def _truncate_head(lines: list[str]) -> tuple[str, int, str | None]:
    if lines and lines[-1] == "":
        lines = lines[:-1]
    kept: list[str] = []
    used = 0
    for index, line in enumerate(lines):
        line_bytes = len(line.encode("utf-8")) + (1 if kept else 0)
        if used + line_bytes > MAX_READ_BYTES:
            return "\n".join(kept), len(kept), "bytes"
        kept.append(line)
        used += line_bytes
        if len(kept) >= MAX_READ_LINES and index < len(lines) - 1:
            return "\n".join(kept), len(kept), "lines"
    return "\n".join(kept), len(kept), None


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


__all__ = [
    "MAX_READ_BYTES",
    "MAX_READ_LINES",
    "ReadArgs",
    "read_tool",
]
