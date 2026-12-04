"""Expose a workflow as one ordinary tool the agent can call."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field

from ..messages import TextContent
from ..output_capture import (
    CapturedOutput,
    OutputCapture,
    spill_clause,
)
from ..truncate import (
    DEFAULT_MAX_BYTES,
    Truncation,
    format_size,
    truncate_head,
)
from ..workflow import Workflow, WorkflowFailed
from .registry import Tool, ToolContext, ToolFailure, ToolOutput, tool

DEFAULT_WORKFLOW_TIMEOUT_S = 600.0


class WorkflowArgs(BaseModel):
    """What one workflow call may choose: the inputs the first node sees."""

    inputs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Inputs for the first node; later nodes also see every earlier "
            "node's outputs."
        ),
    )


def workflow_tool(
    workflow: Workflow, *, timeout_s: float = DEFAULT_WORKFLOW_TIMEOUT_S
) -> Tool:
    """Wrap `workflow` as a tool whose whole run must fit in `timeout_s`."""
    node_lines = "\n".join(
        f"- {node.name}: {node.description}" for node in workflow.nodes
    )
    description = (
        f"{workflow.description}\n\n"
        "Runs these nodes in order:\n"
        f"{node_lines}\n\n"
        "Each node receives `inputs` plus the outputs of every node already run. "
        "Returns JSON with `steps` (each node's `inputs` and `outputs`) and "
        "`outputs` (all outputs merged). A node that fails stops the run: the "
        "error names the node and the nodes that already completed."
    )

    @tool(
        WorkflowArgs,
        name=workflow.name,
        description=description,
        timeout_s=timeout_s,
    )
    async def run(args: WorkflowArgs, ctx: ToolContext) -> ToolOutput:
        try:
            result = await workflow.run(
                args.inputs,
                context=ctx,
            )
        except WorkflowFailed as exc:
            raise _failure(exc) from exc

        payload: dict[str, Any] = {
            "workflow": result.workflow,
            "steps": [
                {
                    "node": step.node,
                    "inputs": step.inputs,
                    "outputs": step.outputs,
                }
                for step in result.steps
            ],
            "outputs": result.outputs,
        }
        return _output(workflow.name, payload)

    return run


def _output(workflow: str, payload: dict[str, Any]) -> ToolOutput:
    """Serialize the result, spilling the full JSON when the model sees a tail."""
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
    captured = _capture("reuben-workflow", text)
    truncation = captured.truncation
    if not truncation.truncated:
        return ToolOutput(content=[TextContent(text=text)], details=payload)

    first = truncation.total_lines - truncation.output_lines + 1
    notice = (
        f"[Workflow '{workflow}' output truncated: showing lines {first}-"
        f"{truncation.total_lines} of {truncation.total_lines}"
        f"{_limit_note(truncation)}. The JSON above is incomplete."
        f"{spill_clause(captured.spill)}]"
    )
    body = f"{truncation.content}\n\n{notice}" if truncation.content else notice
    return ToolOutput(content=[TextContent(text=body)], details=payload)


def _capture(prefix: str, text: str) -> CapturedOutput:
    """Feed one finished text through the shared spill capture."""
    capture = OutputCapture(prefix)
    capture.feed(text.encode("utf-8"))
    return capture.finish()


def _limit_note(truncated: Truncation) -> str:
    """Name the byte limit when bytes, not lines, cut the text."""
    if truncated.truncated_by == "bytes":
        return f" ({format_size(DEFAULT_MAX_BYTES)} limit)"
    return ""


def _failure(error: WorkflowFailed) -> ToolFailure:
    """Turn a stopped node into the tool failure the model should see."""
    cause = error.cause
    detail = str(cause) or type(cause).__name__
    lines = [f"workflow '{error.workflow}' failed at node '{error.node}': {detail}"]
    if error.steps:
        completed = ", ".join(step.node for step in error.steps)
        lines.extend(
            [
                f"Completed nodes: {completed}.",
                "Outputs after those nodes:",
                _bounded_outputs(error.outputs),
                f"Node '{error.node}' may have run partially; check its side "
                "effects before calling the tool again. The next call starts "
                "from the first node.",
            ]
        )

    details: dict[str, Any] = {
        "workflow": error.workflow,
        "node": error.node,
        "error": type(cause).__name__,
        "steps": [
            {
                "node": step.node,
                "inputs": step.inputs,
                "outputs": step.outputs,
            }
            for step in error.steps
        ],
        "outputs": error.outputs,
    }
    if isinstance(cause, ToolFailure) and cause.details is not None:
        details["cause"] = cause.details
    return ToolFailure("\n".join(lines), details=details)


def _bounded_outputs(outputs: dict[str, Any]) -> str:
    """Show the completed prefix, spilling the full JSON when it is cut."""
    text = json.dumps(outputs, ensure_ascii=False, indent=2, default=str)
    captured = _capture("reuben-workflow-failure", text)
    truncated = truncate_head(text)
    if not truncated.truncated:
        return text

    notice = (
        f"[Outputs truncated: showing the first {truncated.output_lines} of "
        f"{truncated.total_lines} lines{_limit_note(truncated)}. The JSON "
        f"above is incomplete.{spill_clause(captured.spill)}]"
    )
    return f"{truncated.content}\n\n{notice}" if truncated.content else notice


__all__ = [
    "DEFAULT_WORKFLOW_TIMEOUT_S",
    "WorkflowArgs",
    "workflow_tool",
]
