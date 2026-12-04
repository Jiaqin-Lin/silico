"""The workflow tool: one tool call, one run."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from app.core.agent_loop import AgentContext
from app.core.messages import (
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    content_text,
)
from app.core.tool_execution import execute_one
from app.core.tools import (
    ToolContext,
    ToolFailure,
    ToolOutput,
    ToolRegistry,
    workflow_tool,
)
from app.core.workflow import Node, Workflow
from tests.fakes import assistant, make_config, new_session


@pytest.fixture(autouse=True)
def temp_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the capture's temporary files at the test's own directory."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def saved_output_path(text: str) -> Path:
    match = re.search(r"Full output: (.+?)\]", text)
    assert match is not None, text
    return Path(match.group(1))


def demo_workflow(*, fail: bool = False) -> Workflow:
    def generate(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
        return {"sequence": "ACD"}

    def evaluate(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
        if fail:
            raise ToolFailure("no structure", details={"code": "no_structure"})
        return {"score": len(inputs["sequence"])}

    return Workflow(
        name="demo_workflow",
        description="Generate then evaluate.",
        nodes=[
            Node(name="generate", description="Generate candidates.", handler=generate),
            Node(name="evaluate", description="Score candidates.", handler=evaluate),
        ],
    )


def payload_of(output: ToolOutput) -> dict[str, Any]:
    return json.loads(content_text(output.content))


def test_the_tool_names_the_workflow_and_lists_its_nodes_in_order() -> None:
    tool = workflow_tool(demo_workflow())

    assert tool.name == "demo_workflow"
    assert tool.timeout_s == 600.0
    assert "Generate then evaluate." in tool.description
    assert tool.description.index("- generate:") < tool.description.index("- evaluate:")
    properties = tool.spec()["function"]["parameters"]["properties"]
    assert set(properties) == {"inputs"}


def test_the_tool_passes_the_call_context_to_every_node() -> None:
    async def scenario() -> None:
        seen: list[ToolContext] = []

        def remember(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            seen.append(ctx)
            return {}

        workflow = Workflow(
            name="context_workflow",
            description="One step.",
            nodes=[Node(name="remember", description="Remember.", handler=remember)],
        )
        tool = workflow_tool(workflow)

        await tool.run(
            tool.args_model.model_validate({}),
            ToolContext(session_id="s1", cwd=Path("/work")),
        )

        assert seen[0].session_id == "s1"
        assert seen[0].cwd == Path("/work")

    asyncio.run(scenario())


def test_a_full_call_returns_each_step_and_the_merged_outputs() -> None:
    async def scenario() -> None:
        tool = workflow_tool(demo_workflow())
        args = tool.args_model.model_validate({"inputs": {"seed": 1}})

        output = await tool.run(args, ToolContext())
        payload = payload_of(output)

        assert payload == {
            "workflow": "demo_workflow",
            "steps": [
                {
                    "node": "generate",
                    "inputs": {"seed": 1},
                    "outputs": {"sequence": "ACD"},
                },
                {
                    "node": "evaluate",
                    "inputs": {"seed": 1, "sequence": "ACD"},
                    "outputs": {"score": 3},
                },
            ],
            "outputs": {"seed": 1, "sequence": "ACD", "score": 3},
        }
        assert output.details == payload

    asyncio.run(scenario())


def test_a_failing_node_becomes_a_tool_failure_naming_the_node() -> None:
    async def scenario() -> None:
        tool = workflow_tool(demo_workflow(fail=True))
        args = tool.args_model.model_validate({"inputs": {}})

        with pytest.raises(ToolFailure) as raised:
            await tool.run(args, ToolContext())

        assert raised.value.content.startswith(
            "workflow 'demo_workflow' failed at node 'evaluate': no structure"
        )
        assert "Completed nodes: generate." in raised.value.content
        assert '"sequence": "ACD"' in raised.value.content
        assert "The next call starts from the first node." in raised.value.content
        assert raised.value.details == {
            "workflow": "demo_workflow",
            "node": "evaluate",
            "error": "ToolFailure",
            "steps": [
                {
                    "node": "generate",
                    "inputs": {},
                    "outputs": {"sequence": "ACD"},
                }
            ],
            "outputs": {"sequence": "ACD"},
            "cause": {"code": "no_structure"},
        }

    asyncio.run(scenario())


def test_a_failing_node_reaches_the_loop_as_a_tool_error() -> None:
    async def scenario() -> None:
        tool = workflow_tool(demo_workflow(fail=True))
        message = assistant(
            ToolCallContent(id="c1", name="demo_workflow", arguments={"inputs": {}}),
            stop_reason="tool_use",
        )

        result = await execute_one(
            message.tool_calls[0],
            context=AgentContext(tools=[tool], messages=[message]),
            assistant_message=message,
            before_tool_call=None,
            after_tool_call=None,
            tool_context=ToolContext(),
        )

        assert result.is_error is True
        assert "failed at node 'evaluate'" in content_text(result.content)
        assert result.details["workflow"] == "demo_workflow"
        assert result.details["steps"] == [
            {
                "node": "generate",
                "inputs": {},
                "outputs": {"sequence": "ACD"},
            }
        ]
        assert result.details["outputs"] == {"sequence": "ACD"}

    asyncio.run(scenario())


def test_an_agent_calls_a_workflow_tool_and_reads_its_result(tmp_path: Path) -> None:
    async def scenario() -> None:
        replies = [
            assistant(
                ToolCallContent(
                    id="c1",
                    name="demo_workflow",
                    arguments={"inputs": {"seed": 1}},
                ),
                stop_reason="tool_use",
            ),
            assistant(TextContent(text="workflow done")),
        ]
        session, _, store = await new_session(
            tmp_path,
            replies,
            config=make_config(tools=("demo_workflow",)),
            tools=ToolRegistry([workflow_tool(demo_workflow())]),
        )

        result = await session.say("run it")

        assert result.output == "workflow done"
        path = await store.path(session.id)
        tool_result = next(
            entry.message
            for entry in path
            if isinstance(entry.message, ToolResultMessage)
        )
        text = content_text(tool_result.content)
        payload = json.loads(text)
        assert payload["workflow"] == "demo_workflow"
        assert [step["node"] for step in payload["steps"]] == [
            "generate",
            "evaluate",
        ]

    asyncio.run(scenario())


def test_a_large_failure_spills_the_complete_outputs_for_retry() -> None:
    async def scenario() -> None:
        def write_a_lot(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"blob": "x" * (60 * 1024)}

        def fail(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            raise RuntimeError("boom")

        workflow = Workflow(
            name="big_failure_workflow",
            description="Write then fail.",
            nodes=[
                Node(name="write", description="Write a blob.", handler=write_a_lot),
                Node(name="fail", description="Fail.", handler=fail),
            ],
        )
        tool = workflow_tool(workflow)

        with pytest.raises(ToolFailure) as raised:
            await tool.run(tool.args_model.model_validate({}), ToolContext())

        text = raised.value.content
        assert "Outputs truncated" in text
        assert "Full output: " in text
        saved = saved_output_path(text)
        assert json.loads(saved.read_text(encoding="utf-8"))["blob"] == "x" * (
            60 * 1024
        )
        assert raised.value.details["outputs"]["blob"] == "x" * (60 * 1024)

    asyncio.run(scenario())


def test_a_large_result_keeps_its_tail_and_saves_the_full_json() -> None:
    async def scenario() -> None:
        def write_a_lot(inputs: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
            return {"blob": "x" * (60 * 1024)}

        workflow = Workflow(
            name="big_workflow",
            description="Write a large result.",
            nodes=[
                Node(name="write", description="Write a blob.", handler=write_a_lot)
            ],
        )
        tool = workflow_tool(workflow)

        output = await tool.run(
            tool.args_model.model_validate({}),
            ToolContext(),
        )
        text = content_text(output.content)

        assert "Workflow 'big_workflow' output truncated" in text
        assert "Full output: " in text
        saved = saved_output_path(text)
        payload = json.loads(saved.read_text(encoding="utf-8"))
        assert payload["workflow"] == "big_workflow"
        assert payload["outputs"]["blob"] == "x" * (60 * 1024)
        assert output.details["outputs"]["blob"] == "x" * (60 * 1024)

    asyncio.run(scenario())
