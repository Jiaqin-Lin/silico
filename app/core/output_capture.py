"""Bounded capture of a stream, with the overflow kept in a file.

A command can write more than the model can read. The tail stays in memory; as
soon as the output passes the limits `truncate_tail` reports, every byte goes to
a file too, including what arrived before that point. The file only exists when
the model was actually missing something, so the truncation notice can always
name it.
"""

from __future__ import annotations

import codecs
import os
import tempfile
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

from .truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    Truncation,
    truncate_tail,
)

__all__ = [
    "CapturedOutput",
    "OutputCapture",
    "Spill",
    "SpillFailed",
    "SpillSaved",
    "spill_clause",
]

# Twice the visible size: the retained tail has to hold every line the notice
# can name, whichever limit cut the output.
TAIL_BYTES = DEFAULT_MAX_BYTES * 2


@dataclass(frozen=True, slots=True)
class SpillSaved:
    """The complete output, in a file the model can read."""

    path: Path


@dataclass(frozen=True, slots=True)
class SpillFailed:
    """Why the complete output could not be saved; only the tail is left."""

    error: str


Spill = SpillSaved | SpillFailed


@dataclass(frozen=True, slots=True)
class CapturedOutput:
    """What a stream wrote: how much the model can see, and the file with the rest."""

    truncation: Truncation
    spill: Spill | None


class OutputCapture:
    """Keeps the end of a stream in memory and the rest in a temporary file.

    `feed` takes the chunks in the order they were written; `finish` closes the
    file and describes what the model can see. Writes are synchronous: a chunk
    is one read's worth and lands in the page cache, and an async file would
    need a worker to keep the order for no gain.
    """

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending: list[bytes] = []
        self._tail = ""
        self._tail_bytes = 0
        self._tail_starts_mid_line = False
        self._total_bytes = 0
        self._newlines = 0
        self._file: BinaryIO | None = None
        self._path: Path | None = None
        self._error: str | None = None

    def feed(self, chunk: bytes) -> None:
        """Take the next chunk of the stream."""
        self._absorb(self._decoder.decode(chunk))
        if self._file is not None:
            self._write(chunk)
            return
        if self._error is not None:
            return
        self._pending.append(chunk)
        if self._over_limit():
            self._open_file()

    def finish(self) -> CapturedOutput:
        """Close the file and describe the output the model can see."""
        self._absorb(self._decoder.decode(b"", final=True))
        stripped = self._tail.rstrip()
        trailing = self._tail[len(stripped) :]
        total_lines = self._newlines - trailing.count("\n") + (1 if stripped else 0)
        total_bytes = self._total_bytes - len(trailing.encode("utf-8"))
        truncated = total_lines > DEFAULT_MAX_LINES or total_bytes > DEFAULT_MAX_BYTES

        self._close_file()
        text = self._clipped(stripped)
        tail_truncation = truncate_tail(text)
        if not truncated:
            self._drop_file()
            return CapturedOutput(tail_truncation, None)

        # The tail may hold less than `truncate_tail` would cut from the whole
        # output, so the counters decide whether it was truncated and why.
        truncation = replace(
            tail_truncation,
            truncated=True,
            truncated_by=(
                tail_truncation.truncated_by
                or ("bytes" if total_bytes > DEFAULT_MAX_BYTES else "lines")
            ),
            total_lines=total_lines,
        )
        return CapturedOutput(truncation, self._spill())

    def _absorb(self, text: str) -> None:
        """Account for decoded text and append it to the retained tail."""
        if not text:
            return
        size = len(text.encode("utf-8"))
        self._total_bytes += size
        self._newlines += text.count("\n")
        self._tail += text
        self._tail_bytes += size
        if self._tail_bytes > TAIL_BYTES:
            self._trim_tail()

    def _trim_tail(self) -> None:
        """Drop the oldest bytes, never splitting a character."""
        data = self._tail.encode("utf-8")
        cut = len(data) - TAIL_BYTES
        while cut < len(data) and (data[cut] & 0xC0) == 0x80:
            cut += 1
        self._tail = data[cut:].decode("utf-8")
        self._tail_bytes = len(data) - cut
        self._tail_starts_mid_line = data[cut - 1] != 0x0A

    def _clipped(self, stripped: str) -> str:
        """The tail without the partial first line that trimming left behind."""
        if not self._tail_starts_mid_line or not stripped:
            return stripped
        newline = stripped.find("\n")
        return stripped if newline == -1 else stripped[newline + 1 :]

    def _over_limit(self) -> bool:
        """Whether the output may already be past a limit, so nothing more is lost."""
        return (
            self._total_bytes > DEFAULT_MAX_BYTES or self._newlines >= DEFAULT_MAX_LINES
        )

    def _open_file(self) -> None:
        """Create the file and write what arrived before the limits were passed."""
        try:
            descriptor, name = tempfile.mkstemp(
                prefix=f"{self._prefix}-", suffix=".log"
            )
            self._file = os.fdopen(descriptor, "wb")
        except OSError as exc:
            self._pending.clear()
            self._error = str(exc)
            return
        self._path = Path(name)
        for chunk in self._pending:
            self._write(chunk)
        self._pending.clear()

    def _write(self, chunk: bytes) -> None:
        """Write to the file, dropping it when it can no longer hold everything."""
        if self._file is None:
            return
        try:
            self._file.write(chunk)
        except OSError as exc:
            self._drop(exc)

    def _close_file(self) -> None:
        """Flush and close the file; a late failure drops it like a failed write."""
        if self._file is None:
            return
        try:
            self._file.close()
        except OSError as exc:
            self._drop(exc)
            return
        self._file = None

    def _drop(self, exc: OSError) -> None:
        """Forget a file that can no longer be the complete output."""
        file, self._file = self._file, None
        self._pending.clear()
        self._error = str(exc)
        if file is not None:
            with suppress(OSError):
                file.close()
        self._drop_file()

    def _drop_file(self) -> None:
        """Remove the file and forget its path."""
        if self._path is None:
            return
        with suppress(OSError):
            self._path.unlink()
        self._path = None

    def _spill(self) -> Spill | None:
        """Where the complete output went, or why it did not."""
        if self._error is not None:
            return SpillFailed(self._error)
        if self._path is not None:
            return SpillSaved(self._path)
        return None


def spill_clause(spill: Spill | None) -> str:
    """The sentence inside a truncation notice that points at the complete output."""
    match spill:
        case SpillSaved(path=path):
            return f" Full output: {path}"
        case SpillFailed(error=error):
            return f" Could not save the full output: {error}"
        case _:
            return ""
