"""Run an ordered list of business nodes behind one tool boundary.

A workflow owns order and data flow, not node internals: a node may run code,
call a model, or call another tool. Each node sees the caller's inputs plus the
outputs already produced, and the first failing node stops the run.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .context import ToolContext

logger = logging.getLogger(__name__)

# Frozen, so one empty context can stand in for every caller that has none.
_EMPTY_CONTEXT = ToolContext()

NodeHandler = Callable[
    [Mapping[str, Any], ToolContext],
    Mapping[str, Any] | None | Awaitable[Mapping[str, Any] | None],
]


@dataclass(frozen=True, slots=True)
class Node:
    """One business step: a name, what it does, and how to run it."""

    name: str
    description: str
    handler: NodeHandler

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise ValueError("node name cannot be empty")
        if not self.description.strip():
            raise ValueError(f"node {self.name!r} needs a description")
        if not callable(self.handler):
            raise TypeError(f"node {self.name!r} handler must be callable")


@dataclass(frozen=True, slots=True)
class WorkflowStep:
    """What one node received and returned, before the output was merged."""

    node: str
    inputs: dict[str, Any]
    outputs: dict[str, Any]


@dataclass(frozen=True, slots=True)
class WorkflowResult:
    """A finished run: what each node saw, and the outputs they merged into."""

    workflow: str
    steps: list[WorkflowStep]
    outputs: dict[str, Any]


class WorkflowFailed(Exception):
    """A node raised; the run stopped there and later nodes did not execute.

    `steps` and `outputs` hold the completed prefix, so a caller can see how far
    the run got before it failed.
    """

    def __init__(
        self,
        workflow: str,
        node: str,
        cause: BaseException,
        *,
        steps: list[WorkflowStep] | None = None,
        outputs: dict[str, Any] | None = None,
    ) -> None:
        detail = str(cause) or type(cause).__name__
        super().__init__(f"workflow {workflow!r} failed at node {node!r}: {detail}")
        self.workflow = workflow
        self.node = node
        self.cause = cause
        self.steps = list(steps or [])
        self.outputs = dict(outputs or {})


class Workflow:
    """An ordered node list that shares one input/output mapping per run."""

    def __init__(
        self,
        *,
        name: str,
        description: str,
        nodes: Sequence[Node],
    ) -> None:
        if not name.strip():
            raise ValueError("workflow name cannot be empty")
        if not description.strip():
            raise ValueError("workflow description cannot be empty")
        if not nodes:
            raise ValueError("a workflow needs at least one node")

        seen: set[str] = set()
        for node in nodes:
            if node.name in seen:
                raise ValueError(
                    f"node {node.name!r} is defined more than once in workflow {name!r}"
                )
            seen.add(node.name)

        self._name = name
        self._description = description
        self._nodes = tuple(nodes)

    @property
    def name(self) -> str:
        """The workflow's permanent name, also the tool name when exposed."""
        return self._name

    @property
    def description(self) -> str:
        """What the workflow does, in the words the model should see."""
        return self._description

    @property
    def nodes(self) -> tuple[Node, ...]:
        """The nodes in execution order; names are unique within a workflow."""
        return self._nodes

    async def run(
        self,
        inputs: Mapping[str, Any] | None = None,
        *,
        context: ToolContext = _EMPTY_CONTEXT,
    ) -> WorkflowResult:
        """Run every node in order, merging each node's outputs into one mapping."""
        outputs = dict(inputs) if inputs is not None else {}
        steps: list[WorkflowStep] = []

        for node in self._nodes:
            node_inputs = dict(outputs)
            try:
                produced = await self._call(
                    node, MappingProxyType(node_inputs), context
                )
                if produced is None:
                    node_outputs: dict[str, Any] = {}
                elif isinstance(produced, Mapping):
                    node_outputs = dict(produced)
                else:
                    raise TypeError(
                        f"node {node.name!r} must return a mapping or None, "
                        f"got {type(produced).__name__}"
                    )
            except Exception as exc:
                logger.exception("workflow %r failed at node %r", self.name, node.name)
                raise WorkflowFailed(
                    self.name,
                    node.name,
                    exc,
                    steps=steps,
                    outputs=outputs,
                ) from exc

            outputs.update(node_outputs)
            steps.append(
                WorkflowStep(
                    node=node.name,
                    inputs=node_inputs,
                    outputs=node_outputs,
                )
            )

        return WorkflowResult(
            workflow=self.name,
            steps=steps,
            outputs=outputs,
        )

    async def _call(
        self,
        node: Node,
        inputs: Mapping[str, Any],
        context: ToolContext,
    ) -> Mapping[str, Any] | None:
        """Call one node, moving sync handlers off the event loop."""
        if inspect.iscoroutinefunction(node.handler):
            return await node.handler(inputs, context)
        return await asyncio.to_thread(node.handler, inputs, context)


__all__ = [
    "Node",
    "NodeHandler",
    "Workflow",
    "WorkflowFailed",
    "WorkflowResult",
    "WorkflowStep",
]
