from __future__ import annotations

import asyncio
import os
import signal
from contextlib import suppress
from pathlib import Path

from pydantic import BaseModel, Field

from ..output_capture import (
    CapturedOutput,
    OutputCapture,
    Spill,
    SpillFailed,
    SpillSaved,
)
from ..truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, format_size
from .registry import ToolContext, ToolFailure, tool

# The outer guard only exists so a wedged child cannot hold a run forever. The
# command's own `timeout` decides when a normal command stops.
MAX_RUN_SECONDS = 60.0 * 60.0

# One read's worth. Big enough that the syscall is not the cost, small enough
# that a command writing gigabytes never sits in memory.
READ_BYTES = 64 * 1024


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
        f"{format_size(DEFAULT_MAX_BYTES)}, whichever is hit first. When it is "
        "truncated, the complete output is saved to a temporary file and the "
        "path is given with the truncation notice. "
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

    capture = OutputCapture("reuben-bash")
    collector = asyncio.create_task(_drain(process.stdout, capture))
    timed_out = False
    try:
        if args.timeout is None:
            await collector
        else:
            await asyncio.wait_for(asyncio.shield(collector), timeout=args.timeout)
    except TimeoutError:
        timed_out = True
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        # The command is dead; what it already wrote is still its output.
        await collector
    code = await process.wait()
    text = _model_output(capture.finish())

    if timed_out:
        note = f"Command timed out after {args.timeout}s"
        raise ToolFailure(f"{text}\n\n{note}" if text else note)
    if code < 0:
        code = 128 + (-code)
    if code != 0:
        note = f"Command exited with code {code}"
        raise ToolFailure(
            f"{text}\n\n{note}" if text else note,
            details={"exit_code": code},
        )
    return text


async def _drain(stream: asyncio.StreamReader, capture: OutputCapture) -> None:
    """Read the command's output to its end, handing every chunk to the capture."""
    while chunk := await stream.read(READ_BYTES):
        capture.feed(chunk)


def _model_output(captured: CapturedOutput) -> str:
    """The output the model sees, saying which lines survived and where the rest is."""
    truncation = captured.truncation
    if not truncation.truncated:
        return truncation.content

    first = truncation.total_lines - truncation.output_lines + 1
    limit = (
        f" ({format_size(DEFAULT_MAX_BYTES)} limit)"
        if truncation.truncated_by == "bytes"
        else ""
    )
    notice = (
        f"[Showing lines {first}-{truncation.total_lines} of "
        f"{truncation.total_lines}{limit}.{_spill_clause(captured.spill)}]"
    )
    return f"{truncation.content}\n\n{notice}" if truncation.content else notice


def _spill_clause(spill: Spill | None) -> str:
    """The sentence inside the notice that points at the complete output."""
    match spill:
        case SpillSaved(path=path):
            return f" Full output: {path}"
        case SpillFailed(error=error):
            return f" Could not save the full output: {error}"
        case _:
            return ""


__all__ = ["BashArgs", "bash_tool"]
