from __future__ import annotations

from pydantic import BaseModel, Field

from ..truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    format_size,
    truncate_head,
)
from .path import resolve_path
from .registry import ToolContext, tool

MAX_READ_LINES = DEFAULT_MAX_LINES
MAX_READ_BYTES = DEFAULT_MAX_BYTES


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
    truncate="none",
    resources=lambda args: ([args.path], []),
)
def read_tool(args: ReadArgs, ctx: ToolContext) -> str:
    path = resolve_path(args.path, ctx.cwd)
    if not path.exists():
        raise ValueError(f"file not found: {path}")
    if not path.is_file():
        raise ValueError(f"not a file: {path}")

    try:
        content = path.read_bytes().decode("utf-8")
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
    if selected and selected[-1] == "":
        selected = selected[:-1]
    start_display = start + 1

    output = truncate_head("\n".join(selected))
    if output.first_line_exceeds_limit:
        size = format_size(len(selected[0].encode("utf-8")))
        return (
            f"[Line {start_display} is {size}, exceeds "
            f"{format_size(MAX_READ_BYTES)} limit.]"
        )

    if output.truncated:
        end_display = start_display + output.output_lines - 1
        next_offset = end_display + 1
        if output.truncated_by == "lines":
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
        return f"{output.content}\n\n{notice}" if output.content else notice

    if end < total_lines:
        remaining = total_lines - end
        return (
            f"{output.content}\n\n[{remaining} more lines in file. "
            f"Use offset={end + 1} to continue.]"
        )
    return output.content


__all__ = [
    "MAX_READ_BYTES",
    "MAX_READ_LINES",
    "ReadArgs",
    "read_tool",
]
