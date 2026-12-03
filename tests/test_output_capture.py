"""What a capture keeps in memory, when it writes a file, and what it reports."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from app.core.output_capture import OutputCapture, SpillFailed, SpillSaved
from app.core.truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES


@pytest.fixture(autouse=True)
def temp_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the capture's temporary files at the test's own directory."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


def test_output_that_fits_keeps_every_line_and_writes_no_file(
    temp_dir: Path,
) -> None:
    capture = OutputCapture("agent-test")
    capture.feed(b"one\ntwo\n")
    captured = capture.finish()

    assert captured.truncation.content == "one\ntwo"
    assert captured.truncation.truncated is False
    assert captured.spill is None
    assert list(temp_dir.iterdir()) == []


def test_passing_the_line_limit_saves_the_whole_output() -> None:
    lines = [f"line {number}" for number in range(1, DEFAULT_MAX_LINES + 2)]
    capture = OutputCapture("agent-test")
    for line in lines:
        capture.feed(f"{line}\n".encode())

    captured = capture.finish()

    assert captured.truncation.truncated is True
    assert captured.truncation.truncated_by == "lines"
    assert captured.truncation.total_lines == DEFAULT_MAX_LINES + 1
    # The tail starts at the second line: the first is the one line over.
    assert captured.truncation.content.startswith("line 2\n")
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_text(encoding="utf-8") == "\n".join(lines) + "\n"


def test_passing_the_byte_limit_keeps_the_end_in_memory() -> None:
    payload = b"x" * (DEFAULT_MAX_BYTES + 10 * 1024)
    capture = OutputCapture("agent-test")
    capture.feed(payload)

    captured = capture.finish()

    assert captured.truncation.truncated_by == "bytes"
    assert captured.truncation.content == payload[-DEFAULT_MAX_BYTES:].decode()
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_bytes() == payload


def test_one_line_longer_than_the_tail_still_shows_its_end() -> None:
    payload = b"y" * (DEFAULT_MAX_BYTES * 3)
    capture = OutputCapture("agent-test")
    for start in range(0, len(payload), 16 * 1024):
        capture.feed(payload[start : start + 16 * 1024])

    captured = capture.finish()

    assert captured.truncation.content == payload[-DEFAULT_MAX_BYTES:].decode()
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_bytes() == payload


def test_a_single_line_that_ends_with_a_newline_keeps_its_end() -> None:
    payload = b"z" * (DEFAULT_MAX_BYTES * 3) + b"\n"
    capture = OutputCapture("agent-test")
    for start in range(0, len(payload), 16 * 1024):
        capture.feed(payload[start : start + 16 * 1024])

    captured = capture.finish()

    assert captured.truncation.truncated is True
    assert captured.truncation.truncated_by == "bytes"
    assert captured.truncation.total_lines == 1
    assert captured.truncation.content == payload.rstrip()[-DEFAULT_MAX_BYTES:].decode()
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_bytes() == payload


def test_a_line_too_large_to_show_is_still_reported_as_truncated() -> None:
    payload = b"z" * (DEFAULT_MAX_BYTES * 3) + b"\nx"
    capture = OutputCapture("agent-test")
    for start in range(0, len(payload), 16 * 1024):
        capture.feed(payload[start : start + 16 * 1024])

    captured = capture.finish()

    assert captured.truncation.truncated is True
    assert captured.truncation.truncated_by == "bytes"
    assert captured.truncation.total_lines == 2
    assert captured.truncation.content == "x"
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_bytes() == payload


def test_the_tail_is_cut_between_characters_and_not_through_one() -> None:
    payload = "é".encode() * (DEFAULT_MAX_BYTES * 2)
    capture = OutputCapture("agent-test")
    for start in range(0, len(payload), 16 * 1024):
        capture.feed(payload[start : start + 16 * 1024])

    captured = capture.finish()

    assert "\ufffd" not in captured.truncation.content
    assert payload.decode("utf-8").endswith(captured.truncation.content)
    assert len(captured.truncation.content.encode("utf-8")) <= DEFAULT_MAX_BYTES


def test_a_run_of_blank_lines_is_not_truncation_and_leaves_no_file(
    temp_dir: Path,
) -> None:
    capture = OutputCapture("agent-test")
    capture.feed(b"\n" * (DEFAULT_MAX_LINES + 5))

    captured = capture.finish()

    assert captured.truncation.content == ""
    assert captured.truncation.truncated is False
    assert captured.spill is None
    assert list(temp_dir.iterdir()) == []


def test_broken_utf8_is_replaced_in_memory_and_kept_as_bytes() -> None:
    payload = b"\xff" * (DEFAULT_MAX_BYTES + 1024)
    capture = OutputCapture("agent-test")
    capture.feed(payload)

    captured = capture.finish()

    assert "\ufffd" in captured.truncation.content
    assert isinstance(captured.spill, SpillSaved)
    assert captured.spill.path.read_bytes() == payload


def test_a_file_that_cannot_be_created_is_reported_with_the_tail_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("", encoding="utf-8")
    monkeypatch.setattr(tempfile, "tempdir", str(blocked))

    capture = OutputCapture("agent-test")
    capture.feed(b"".join(f"line {number}\n".encode() for number in range(3000)))

    captured = capture.finish()

    assert captured.truncation.truncated is True
    assert captured.truncation.content.startswith("line 1000\n")
    assert isinstance(captured.spill, SpillFailed)
    assert captured.spill.error
