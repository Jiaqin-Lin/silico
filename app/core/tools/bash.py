from __future__ import annotations

import asyncio
import os
import signal
from contextlib import suppress
from pathlib import Path

from pydantic import BaseModel, Field

from ..truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size, truncate_tail
from .registry import ToolContext, ToolFailure, tool

# The outer guard only exists so a wedged child cannot hold a run forever. The
# command's own `timeout` decides when a normal command stops.
MAX_RUN_SECONDS = 60.0 * 60.0


class BashArgs(BaseModel):
    command: str = Field(description="Shell command to execute")
    timeout: float | None = Field(
        default=None,
        gt=0,
        description="Timeout in seconds (optional, no default timeout)",
    )


@tool(
    BashArgs,
    name="bash",
    description=(
        "Execute a bash command and return its combined stdout and stderr. "
        f"Output is truncated to the last {DEFAULT_MAX_LINES} lines or "
        f"{format_size(DEFAULT_MAX_BYTES)}, whichever is hit first. "
        "The working directory is the session's working directory."
    ),
    timeout_s=MAX_RUN_SECONDS,
)
async def bash_tool(args: BashArgs, ctx: ToolContext) -> str:
    cwd = ctx.cwd or Path.cwd()
    process = await asyncio.create_subprocess_exec(
        "/bin/bash",
        "-lc",
        args.command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    assert process.stdout is not None

    collector = asyncio.create_task(process.communicate())
    try:
        if args.timeout is None:
            output, _ = await collector
        else:
            output, _ = await asyncio.wait_for(
                asyncio.shield(collector), timeout=args.timeout
            )
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        output, _ = await collector
        text = _bounded_tail(_decode(output))
        note = f"Command timed out after {args.timeout}s"
        raise ToolFailure(f"{text}\n\n{note}" if text else note) from None

    text = _bounded_tail(_decode(output))
    code = process.returncode
    if code is None:
        raise ToolFailure(f"{text}\n\nCommand terminated without an exit code")
    if code < 0:
        code = 128 + (-code)
    if code != 0:
        note = f"Command exited with code {code}"
        content = f"{text}\n\n{note}" if text else note
        raise ToolFailure(content, details={"exit_code": code})
    return text


def _bounded_tail(text: str) -> str:
    """Keep the last 2000 lines or 50KB, and say which lines survived."""
    output = truncate_tail(text)
    if not output.truncated:
        return text
    start = output.total_lines - output.output_lines + 1
    limit = (
        f" ({format_size(DEFAULT_MAX_BYTES)} limit)"
        if output.truncated_by == "bytes"
        else ""
    )
    notice = (
        f"[Showing lines {start}-{output.total_lines} of {output.total_lines}{limit}.]"
    )
    return f"{output.content}\n\n{notice}" if output.content else notice


def _decode(output: bytes) -> str:
    return output.decode("utf-8", errors="replace").rstrip()


__all__ = ["BashArgs", "bash_tool"]
