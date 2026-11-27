from __future__ import annotations

from pydantic import BaseModel, Field

from .path import resolve_path
from .registry import ToolContext, tool


class WriteArgs(BaseModel):
    path: str = Field(description="Path to the file to write (relative or absolute)")
    content: str = Field(description="Content to write to the file")


@tool(
    WriteArgs,
    name="write",
    description=(
        "Write content to a file. Creates the file if it doesn't exist, overwrites "
        "if it does. Automatically creates parent directories."
    ),
    timeout_s=30.0,
    truncate="none",
    resources=lambda args: ([], [args.path]),
)
def write_tool(args: WriteArgs, ctx: ToolContext) -> str:
    path = resolve_path(args.path, ctx.cwd)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(args.content.encode("utf-8"))
    except OSError as exc:
        raise ValueError(f"could not write {path}: {exc}") from exc
    return f"Successfully wrote to {args.path}"


__all__ = ["WriteArgs", "write_tool"]
