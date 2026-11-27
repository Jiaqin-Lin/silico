from __future__ import annotations

from dataclasses import dataclass

from pydantic import BaseModel, Field

from .path import resolve_path
from .registry import ToolContext, tool


class Edit(BaseModel):
    oldText: str = Field(
        description=(
            "Exact text for one targeted replacement. It must be unique in the "
            "original file and must not overlap with any other edits[].oldText in "
            "the same call."
        )
    )
    newText: str = Field(description="Replacement text for this targeted edit.")


class EditArgs(BaseModel):
    path: str = Field(description="Path to the file to edit (relative or absolute)")
    edits: list[Edit] = Field(
        min_length=1,
        description=(
            "One or more targeted replacements. Each edit is matched against the "
            "original file, not incrementally. Do not include overlapping or "
            "nested edits. If two changes touch the same block or nearby lines, "
            "merge them into one edit instead of emitting overlapping edits."
        ),
    )


@dataclass(slots=True)
class _Match:
    index: int
    start: int
    end: int
    text: str


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _line_ending(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\r" in text:
        return "\r"
    return "\n"


def _apply(content: str, matches: list[_Match]) -> str:
    updated = content
    for match in sorted(matches, key=lambda item: item.start, reverse=True):
        updated = updated[: match.start] + match.text + updated[match.end :]
    return updated


@tool(
    EditArgs,
    name="edit",
    description=(
        "Edit a single file using exact text replacement. Every edits[].oldText "
        "must match a unique, non-overlapping region of the original file. If two "
        "changes affect the same block or nearby lines, merge them into one edit "
        "instead of emitting overlapping edits. Do not include large unchanged "
        "regions just to connect distant changes."
    ),
    timeout_s=30.0,
    truncate="none",
    resources=lambda args: ([], [args.path]),
)
def edit_tool(args: EditArgs, ctx: ToolContext) -> str:
    path = resolve_path(args.path, ctx.cwd)
    if not path.exists():
        raise ValueError(f"could not edit file: {path} does not exist")
    if not path.is_file():
        raise ValueError(f"could not edit file: {path} is not a file")

    try:
        raw = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"file is not valid UTF-8 text: {path}") from exc
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc

    bom = raw.startswith("\ufeff")
    text = raw[1:] if bom else raw
    ending = _line_ending(text)
    normalized = _normalize(text)

    matches: list[_Match] = []
    for index, edit in enumerate(args.edits):
        old = _normalize(edit.oldText)
        new = _normalize(edit.newText)
        if old == "":
            raise ValueError(
                f"edits[{index}].oldText must not be empty in {args.path}"
            )
        occurrences = normalized.count(old)
        if occurrences == 0:
            raise ValueError(
                f"could not find edits[{index}].oldText in {args.path}; "
                "provide the exact text from the file"
            )
        if occurrences > 1:
            raise ValueError(
                f"found {occurrences} occurrences of edits[{index}].oldText in "
                f"{args.path}; each oldText must be unique"
            )
        start = normalized.index(old)
        matches.append(
            _Match(index=index, start=start, end=start + len(old), text=new)
        )

    ordered = sorted(matches, key=lambda item: item.start)
    for previous, current in zip(ordered, ordered[1:], strict=False):
        if current.start < previous.end:
            raise ValueError(
                f"edits[{previous.index}] and edits[{current.index}] overlap in "
                f"{args.path}; merge them into one edit"
            )

    updated = _apply(normalized, matches)
    if updated == normalized:
        raise ValueError(
            f"no changes made to {args.path}; the replacement produced "
            "identical content"
        )

    if ending != "\n":
        updated = updated.replace("\n", ending)
    if bom:
        updated = "\ufeff" + updated

    try:
        path.write_bytes(updated.encode("utf-8"))
    except OSError as exc:
        raise ValueError(f"cannot write {path}: {exc}") from exc
    return f"Successfully replaced {len(args.edits)} block(s) in {args.path}."


__all__ = ["Edit", "EditArgs", "edit_tool"]
