import asyncio
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

from app.core.agent_loop import AgentContext
from app.core.messages import AssistantMessage, ToolCallContent, content_text
from app.core.tool_execution import execute_one
from app.core.tools import (
    Edit,
    Tool,
    ToolContext,
    ToolResult,
    bash_tool,
    edit_tool,
    read_tool,
    write_tool,
)


def run_tool(tool: Tool, arguments: dict[str, Any], cwd: Path) -> ToolResult:
    call = ToolCallContent(id="call", name=tool.name, arguments=arguments)
    return asyncio.run(
        execute_one(
            call,
            context=AgentContext(tools=[tool]),
            assistant_message=AssistantMessage(model="test"),
            before_tool_call=None,
            after_tool_call=None,
            tool_context=ToolContext(cwd=cwd),
        )
    )


def saved_output_path(result: ToolResult) -> Path:
    """The file the truncation notice named, so a test can read it."""
    match = re.search(r"Full output: (.+?)\]", content_text(result.content))
    assert match is not None, content_text(result.content)
    return Path(match.group(1))


def test_write_creates_parents_and_replaces_content(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "file.txt"

    result = run_tool(write_tool, {"path": str(target), "content": "first"}, tmp_path)
    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == "first"

    result = run_tool(write_tool, {"path": str(target), "content": "second"}, tmp_path)
    assert result.is_error is False
    assert target.read_text(encoding="utf-8") == "second"


def test_edit_replaces_disjoint_blocks_against_the_original(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("a\nb\nc\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {
            "path": str(target),
            "edits": [
                {"oldText": "a", "newText": "A"},
                {"oldText": "c", "newText": "C"},
            ],
        },
        tmp_path,
    )

    assert result.is_error is False
    assert "Successfully replaced 2 block(s)" in content_text(result.content)
    assert target.read_text(encoding="utf-8") == "A\nb\nC\n"


def test_edit_requires_a_unique_old_text(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("x\nx\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {"path": str(target), "edits": [{"oldText": "x", "newText": "y"}]},
        tmp_path,
    )

    assert result.is_error is True
    assert "2 occurrences" in content_text(result.content)
    assert target.read_text(encoding="utf-8") == "x\nx\n"


def test_edit_reports_missing_text_without_writing(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("hello\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {"path": str(target), "edits": [{"oldText": "absent", "newText": "x"}]},
        tmp_path,
    )

    assert result.is_error is True
    assert "could not find" in content_text(result.content)
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_edit_rejects_overlapping_blocks(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("aab\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {
            "path": str(target),
            "edits": [
                {"oldText": "aa", "newText": "x"},
                {"oldText": "ab", "newText": "y"},
            ],
        },
        tmp_path,
    )

    assert result.is_error is True
    assert "overlap" in content_text(result.content)
    assert target.read_text(encoding="utf-8") == "aab\n"


def test_edit_preserves_crlf_and_a_bom(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("\ufeffone\r\ntwo\r\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {
            "path": str(target),
            "edits": [
                {"oldText": "one\ntwo", "newText": "three\nfour"},
            ],
        },
        tmp_path,
    )

    assert result.is_error is False
    assert target.read_bytes() == "\ufeffthree\r\nfour\r\n".encode("utf-8")


def test_edit_rejects_a_change_that_changes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "file.txt"
    target.write_text("same\n", encoding="utf-8")

    result = run_tool(
        edit_tool,
        {"path": str(target), "edits": [{"oldText": "same", "newText": "same"}]},
        tmp_path,
    )

    assert result.is_error is True
    assert "no changes" in content_text(result.content)


def test_edit_schema_uses_the_camel_case_field_names() -> None:
    parameters = edit_tool.spec()["function"]["parameters"]
    edit = parameters["$defs"]["Edit"]

    assert set(edit["properties"]) == {"oldText", "newText"}
    assert parameters["properties"]["edits"]["minItems"] == 1


def test_bash_combines_stdout_and_stderr(tmp_path: Path) -> None:
    result = run_tool(
        bash_tool,
        {"command": "echo out; echo err >&2"},
        tmp_path,
    )

    assert result.is_error is False
    assert content_text(result.content) == "out\nerr"


def test_bash_uses_the_context_working_directory(tmp_path: Path) -> None:
    result = run_tool(bash_tool, {"command": "pwd"}, tmp_path)

    assert result.is_error is False
    assert content_text(result.content) == str(tmp_path.resolve())


def test_bash_non_zero_exit_keeps_the_output(tmp_path: Path) -> None:
    result = run_tool(
        bash_tool,
        {"command": "echo before; exit 3"},
        tmp_path,
    )

    assert result.is_error is True
    assert "before" in content_text(result.content)
    assert "code 3" in content_text(result.content)
    assert result.details == {"exit_code": 3}
    # The structured detail and the model-facing sentence say the same thing.
    assert str(result.details["exit_code"]) in content_text(result.content)


def test_bash_timeout_kills_the_command(tmp_path: Path) -> None:
    result = run_tool(
        bash_tool,
        {"command": "echo started; sleep 5", "timeout": 0.05},
        tmp_path,
    )

    assert result.is_error is True
    assert "started" in content_text(result.content)
    assert "timed out after" in content_text(result.content)


def test_bash_truncation_keeps_the_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    result = run_tool(bash_tool, {"command": "seq 1 3000"}, tmp_path)

    assert result.is_error is False
    assert content_text(result.content).startswith("1001\n")
    assert "[Showing lines 1001-3000 of 3000. Full output: " in content_text(
        result.content
    )


def test_bash_saves_the_whole_output_when_it_truncates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    result = run_tool(bash_tool, {"command": "seq 1 3000"}, tmp_path)

    saved = saved_output_path(result)
    assert saved.read_text(encoding="utf-8") == "".join(
        f"{number}\n" for number in range(1, 3001)
    )


def test_bash_says_why_the_full_output_could_not_be_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(blocked))

    result = run_tool(bash_tool, {"command": "seq 1 3000"}, tmp_path)

    assert result.is_error is False
    text = content_text(result.content)
    assert text.startswith("1001\n")
    assert "Could not save the full output: " in text


def test_builtin_tools_declare_the_paths_they_touch() -> None:
    assert read_tool.resources is not None
    assert read_tool.resources(read_tool.args_model(path="a.txt")) == (
        ["a.txt"],
        [],
    )

    assert write_tool.resources is not None
    assert write_tool.resources(write_tool.args_model(path="b.txt", content="")) == (
        [],
        ["b.txt"],
    )

    assert edit_tool.resources is not None
    assert edit_tool.resources(
        edit_tool.args_model(path="c.txt", edits=[Edit(oldText="x", newText="y")])
    ) == ([], ["c.txt"])

    assert bash_tool.resources is None
