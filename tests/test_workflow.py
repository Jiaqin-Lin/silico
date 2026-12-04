"""Workflow runs nodes in order and stops at the first failure."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from app.core.context import ToolContext
from app.core.workflow import Node, Workflow, WorkflowFailed


def test_a_run_runs_every_node_and_merges_their_outputs() -> None:
    async def scenario() -> None:
        seen: list[tuple[str, dict[str, Any]]] = []

        def first(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            seen.append(("first", dict(inputs)))
            return {"a": 1}

        async def second(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            seen.append(("second", dict(inputs)))
            return {"b": inputs["a"] + 1}

        workflow = Workflow(
            name="demo",
            description="Two steps.",
            nodes=[
                Node(name="first", description="Produce a.", handler=first),
                Node(name="second", description="Use a.", handler=second),
            ],
        )

        result = await workflow.run({"seed": 0})

        assert seen == [
            ("first", {"seed": 0}),
            ("second", {"seed": 0, "a": 1}),
        ]
        assert [step.node for step in result.steps] == ["first", "second"]
        assert [step.inputs for step in result.steps] == [
            {"seed": 0},
            {"seed": 0, "a": 1},
        ]
        assert [step.outputs for step in result.steps] == [{"a": 1}, {"b": 2}]
        assert result.outputs == {"seed": 0, "a": 1, "b": 2}

    asyncio.run(scenario())


def test_each_step_records_the_inputs_it_received() -> None:
    async def scenario() -> None:
        def first(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"value": 1, "sequence": "ACD"}

        def second(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"value": 2}

        def third(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"done": True}

        workflow = Workflow(
            name="demo",
            description="Three steps with an overwrite.",
            nodes=[
                Node(name="first", description="First.", handler=first),
                Node(name="second", description="Second.", handler=second),
                Node(name="third", description="Third.", handler=third),
            ],
        )

        result = await workflow.run({"seed": 0})

        assert [step.inputs for step in result.steps] == [
            {"seed": 0},
            {"seed": 0, "value": 1, "sequence": "ACD"},
            {"seed": 0, "value": 2, "sequence": "ACD"},
        ]
        assert result.outputs == {
            "seed": 0,
            "value": 2,
            "sequence": "ACD",
            "done": True,
        }

    asyncio.run(scenario())


def test_a_node_sees_the_session_and_workspace_of_the_call() -> None:
    async def scenario() -> None:
        seen: list[ToolContext] = []

        def remember(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            seen.append(ctx)
            return {}

        workflow = Workflow(
            name="demo",
            description="One step.",
            nodes=[Node(name="remember", description="Remember.", handler=remember)],
        )

        await workflow.run(context=ToolContext(session_id="s1", cwd=Path("/work")))

        assert seen[0].session_id == "s1"
        assert seen[0].cwd == Path("/work")

    asyncio.run(scenario())


def test_a_failing_node_stops_the_run_and_names_the_node() -> None:
    async def scenario() -> None:
        ran: list[str] = []

        def generate(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            ran.append("generate")
            return {"sequence": "ACD"}

        def evaluate(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            ran.append("evaluate")
            raise RuntimeError("no structure")

        def rank(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            ran.append("rank")
            return {}

        workflow = Workflow(
            name="demo",
            description="Generate, evaluate, rank.",
            nodes=[
                Node(name="generate", description="Generate.", handler=generate),
                Node(name="evaluate", description="Evaluate.", handler=evaluate),
                Node(name="rank", description="Rank.", handler=rank),
            ],
        )

        with pytest.raises(WorkflowFailed) as raised:
            await workflow.run({"seed": 0})

        assert raised.value.workflow == "demo"
        assert raised.value.node == "evaluate"
        assert isinstance(raised.value.cause, RuntimeError)
        assert [step.node for step in raised.value.steps] == ["generate"]
        assert raised.value.steps[0].inputs == {"seed": 0}
        assert raised.value.outputs == {"seed": 0, "sequence": "ACD"}
        assert "workflow 'demo' failed at node 'evaluate': no structure" in str(
            raised.value
        )
        assert ran == ["generate", "evaluate"]

    asyncio.run(scenario())


def test_a_node_failure_is_logged_with_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        def fail(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            raise RuntimeError("no structure")

        workflow = Workflow(
            name="demo",
            description="One failing step.",
            nodes=[Node(name="evaluate", description="Fail.", handler=fail)],
        )

        with (
            caplog.at_level(logging.ERROR, logger="app.core.workflow"),
            pytest.raises(WorkflowFailed),
        ):
            await workflow.run()

    asyncio.run(scenario())

    assert "workflow 'demo' failed at node 'evaluate'" in caplog.text
    assert "RuntimeError: no structure" in caplog.text
    assert "Traceback" in caplog.text


def test_a_node_that_returns_a_non_mapping_fails_the_run() -> None:
    async def scenario() -> None:
        workflow = Workflow(
            name="demo",
            description="One broken step.",
            nodes=[
                Node(
                    name="broken",
                    description="Return a list by mistake.",
                    handler=lambda _, _ctx: [1, 2],
                )
            ],
        )

        with pytest.raises(WorkflowFailed) as raised:
            await workflow.run()

        assert raised.value.node == "broken"
        assert "must return a mapping or None, got list" in str(raised.value)

    asyncio.run(scenario())


def test_a_node_may_return_none_and_change_nothing() -> None:
    async def scenario() -> None:
        workflow = Workflow(
            name="demo",
            description="One side effect.",
            nodes=[
                Node(
                    name="side_effect",
                    description="Only record something.",
                    handler=lambda _, _ctx: None,
                )
            ],
        )

        result = await workflow.run({"seed": 1})

        assert result.steps[0].outputs == {}
        assert result.outputs == {"seed": 1}

    asyncio.run(scenario())


def test_a_later_node_can_replace_an_earlier_output() -> None:
    async def scenario() -> None:
        workflow = Workflow(
            name="demo",
            description="Two writers.",
            nodes=[
                Node(
                    name="first",
                    description="Write value.",
                    handler=lambda _, _ctx: {"value": 1},
                ),
                Node(
                    name="second",
                    description="Replace value.",
                    handler=lambda _, _ctx: {"value": 2},
                ),
            ],
        )

        result = await workflow.run()

        assert result.outputs == {"value": 2}

    asyncio.run(scenario())


def test_a_node_cannot_change_the_run_inputs_by_mutating_them() -> None:
    async def scenario() -> None:
        def try_to_mutate(
            inputs: Mapping[str, Any], ctx: ToolContext
        ) -> dict[str, Any]:
            with suppress(TypeError):
                inputs["seed"] = 99  # type: ignore[index]
            return {}

        workflow = Workflow(
            name="demo",
            description="One writer.",
            nodes=[
                Node(
                    name="try_to_mutate",
                    description="Attempt to change the input.",
                    handler=try_to_mutate,
                )
            ],
        )

        result = await workflow.run({"seed": 1})

        assert result.outputs == {"seed": 1}

    asyncio.run(scenario())


def test_workflows_reject_duplicate_node_names() -> None:
    node = Node(name="same", description="First.", handler=lambda _, _ctx: None)

    with pytest.raises(ValueError, match="defined more than once"):
        Workflow(name="demo", description="Two steps.", nodes=[node, node])


def test_workflows_need_at_least_one_node() -> None:
    with pytest.raises(ValueError, match="at least one node"):
        Workflow(name="demo", description="Empty.", nodes=[])


def test_nodes_need_a_name_and_a_description() -> None:
    with pytest.raises(ValueError, match="name cannot be empty"):
        Node(name=" ", description="First.", handler=lambda _, _ctx: None)

    with pytest.raises(ValueError, match="needs a description"):
        Node(name="first", description=" ", handler=lambda _, _ctx: None)
