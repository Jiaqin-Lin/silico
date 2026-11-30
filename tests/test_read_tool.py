import asyncio
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.core.agent_loop import AgentContext
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ToolCallContent,
    content_text,
)
from app.core.tool_execution import execute_one
from app.core.tools import ToolResult, read_tool


async def read(path: Path | str, **kwargs: object) -> ToolResult:
    call = ToolCallContent(
        id="call", name="read", arguments={"path": str(path), **kwargs}
    )
    return await execute_one(
        call,
        context=AgentContext(tools=[read_tool]),
        assistant_message=AssistantMessage(model="test"),
        before_tool_call=None,
        after_tool_call=None,
    )


def test_reads_a_whole_file(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("one\ntwo\n", encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert content_text(result.content) == "one\ntwo"


def test_offset_and_limit_continue_a_file(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\nc\nd\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=2, limit=2))

    assert result.is_error is False
    assert content_text(result.content).startswith("b\nc")
    assert "2 more lines in file" in content_text(result.content)
    assert "offset=4" in content_text(result.content)


def test_offset_beyond_end_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=5))

    assert result.is_error is True
    assert "beyond end of file" in content_text(result.content)


def test_missing_file_is_an_error(tmp_path: Path) -> None:
    result = asyncio.run(read(tmp_path / "missing.txt"))

    assert result.is_error is True
    assert "file not found" in content_text(result.content)


def test_missing_offset_points_at_the_next_read(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=1, limit=1))

    assert result.is_error is False
    assert content_text(result.content).startswith("a")
    assert "offset=2" in content_text(result.content)


def test_reads_relative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "file.txt"
    path.write_text("relative", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = asyncio.run(read("file.txt"))

    assert result.is_error is False
    assert content_text(result.content) == "relative"


def test_truncates_to_two_thousand_lines(tmp_path: Path) -> None:
    path = tmp_path / "many.txt"
    path.write_text("\n".join(str(i) for i in range(1, 2101)) + "\n", encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "Showing lines 1-2000 of 2101" in content_text(result.content)
    assert "offset=2001" in content_text(result.content)


def test_truncates_to_fifty_kilobytes(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    path.write_text(("x" * 1024 + "\n") * 100, encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "Showing lines 1-49 of 101" in content_text(result.content)
    assert "50.0KB limit" in content_text(result.content)
    assert "offset=50" in content_text(result.content)


def test_first_line_over_the_byte_limit_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "huge-line.txt"
    path.write_text("x" * (60 * 1024), encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "exceeds 50.0KB limit" in content_text(result.content)


def test_an_image_is_read_as_a_note_and_an_image_block(tmp_path: Path) -> None:
    path = tmp_path / "picture.png"
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    path.write_bytes(buffer.getvalue())

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert isinstance(result.content, list)
    note = next(block for block in result.content if isinstance(block, TextContent))
    image = next(block for block in result.content if isinstance(block, ImageContent))
    assert note.text == "Read image file [image/png]"
    assert image.mime_type == "image/png"
    assert image.data


def test_a_bmp_is_reported_as_converted(tmp_path: Path) -> None:
    path = tmp_path / "picture.bmp"
    buffer = BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="BMP")
    path.write_bytes(buffer.getvalue())

    result = asyncio.run(read(path))

    assert result.is_error is False
    note = next(block for block in result.content if isinstance(block, TextContent))
    assert "converted from image/bmp" in note.text
    image = next(block for block in result.content if isinstance(block, ImageContent))
    assert image.mime_type == "image/png"


def test_binary_bytes_that_are_not_an_image_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "blob.bin"
    path.write_bytes(b"\xff\xfe\x00\x01")

    result = asyncio.run(read(path))

    assert result.is_error is True
    assert "neither an image nor valid UTF-8 text" in content_text(result.content)
