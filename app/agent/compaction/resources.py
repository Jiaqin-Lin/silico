"""Which files a summarized range touched, as the tools themselves declare it.

Nothing here recognizes tool names. A tool that wants its calls counted in a
summary declares `resources(args) -> (reads, writes)`, and this module asks the
declaration for every call it finds. The output format is copied from pi's
`compaction/utils.ts`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from pydantic import ValidationError

from app.core.messages import (
    AssistantMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
    Message,
)
from app.core.tools import Tool

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FileOperations:
    read: set[str] = field(default_factory=set)
    modified: set[str] = field(default_factory=set)

    def include(self, reads: Iterable[str] = (), modified: Iterable[str] = ()) -> None:
        self.read.update(reads)
        self.modified.update(modified)

    def lists(self) -> tuple[list[str], list[str]]:
        """Files only read, and files changed, both sorted."""
        return sorted(self.read - self.modified), sorted(self.modified)


def collect_resources(
    messages: Sequence[Message], tools: Sequence[Tool]
) -> FileOperations:
    """Ask each tool's declaration about every call in these messages."""
    declared = {tool.name: tool for tool in tools if tool.resources is not None}
    operations = FileOperations()

    for message in messages:
        if isinstance(message, (BranchSummaryMessage, CompactionSummaryMessage)):
            operations.include(message.read_files, message.modified_files)
            continue
        if not isinstance(message, AssistantMessage):
            continue
        for call in message.tool_calls:
            tool = declared.get(call.name)
            if tool is None or tool.resources is None:
                continue
            try:
                arguments = tool.args_model.model_validate(call.arguments)
            except ValidationError:
                # A call that never ran also never touched a file.
                continue
            try:
                reads, writes = tool.resources(arguments)
            except Exception:
                logger.exception(
                    "tool '%s' has a broken resource declaration", tool.name
                )
                continue
            operations.include(reads, writes)

    return operations


def format_file_operations(
    read_files: Sequence[str], modified_files: Sequence[str]
) -> str:
    """The file lists a summary ends with, or nothing when no file was touched."""
    sections: list[str] = []
    if read_files:
        sections.append(f"<read-files>\n{'\n'.join(read_files)}\n</read-files>")
    if modified_files:
        sections.append(
            f"<modified-files>\n{'\n'.join(modified_files)}\n</modified-files>"
        )
    if not sections:
        return ""
    return f"\n\n{'\n\n'.join(sections)}"


__all__ = [
    "FileOperations",
    "collect_resources",
    "format_file_operations",
]
