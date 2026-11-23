import asyncio
from pathlib import Path

import pytest

from app.infra.tools import ToolContext, ToolRegistry, read_tool


async def read(path: Path | str, **kwargs: object):
    registry = ToolRegistry([read_tool])
    return await registry.call(
        "read", {"path": str(path), **kwargs}, ToolContext()
    )


def test_reads_a_whole_file(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("one\ntwo\n", encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert result.content == "one\ntwo"


def test_offset_and_limit_continue_a_file(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\nc\nd\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=2, limit=2))

    assert result.is_error is False
    assert result.content.startswith("b\nc")
    assert "2 more lines in file" in result.content
    assert "offset=4" in result.content


def test_offset_beyond_end_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=5))

    assert result.is_error is True
    assert "beyond end of file" in result.content


def test_missing_file_is_an_error(tmp_path: Path) -> None:
    result = asyncio.run(read(tmp_path / "missing.txt"))

    assert result.is_error is True
    assert "file not found" in result.content


def test_missing_offset_points_at_the_next_read(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("a\nb\n", encoding="utf-8")

    result = asyncio.run(read(path, offset=1, limit=1))

    assert result.is_error is False
    assert result.content.startswith("a")
    assert "offset=2" in result.content


def test_reads_relative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "file.txt"
    path.write_text("relative", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    result = asyncio.run(read("file.txt"))

    assert result.is_error is False
    assert result.content == "relative"


def test_truncates_to_two_thousand_lines(tmp_path: Path) -> None:
    path = tmp_path / "many.txt"
    path.write_text("\n".join(str(i) for i in range(1, 2101)) + "\n", encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "Showing lines 1-2000 of 2101" in result.content
    assert "offset=2001" in result.content


def test_truncates_to_fifty_kilobytes(tmp_path: Path) -> None:
    path = tmp_path / "big.txt"
    path.write_text(("x" * 1024 + "\n") * 100, encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "Showing lines 1-49 of 101" in result.content
    assert "50.0KB limit" in result.content
    assert "offset=50" in result.content


def test_first_line_over_the_byte_limit_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "huge-line.txt"
    path.write_text("x" * (60 * 1024), encoding="utf-8")

    result = asyncio.run(read(path))

    assert result.is_error is False
    assert "exceeds 50.0KB limit" in result.content


def test_read_output_uses_the_tool_limit(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("x" * 100, encoding="utf-8")
    registry = ToolRegistry([read_tool], max_output_chars=10)

    result = asyncio.run(
        registry.call("read", {"path": str(path)}, ToolContext())
    )

    assert result.is_error is False
    assert result.content == "x" * 100
    assert "truncate" not in result.content
