"""Turn stored entries into the JSON a window draws.

The transcript and the entry drawer are two views of the same path. Tool results
are attached to the call that produced them instead of becoming bubbles, while
the drawer still lists every entry so a user can pick a branch point.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.agent.session import is_branch_point
from app.agent.skills import Skill
from app.core.messages import (
    AssistantMessage,
    Content,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
    image_blocks,
)
from app.store import (
    BranchSummaryEntry,
    CompactionEntry,
    ContextEditEntry,
    Entry,
    MessageEntry,
    ModelChangeEntry,
    SessionInfoEntry,
    ThinkingLevelChangeEntry,
)

from .markdown import render_markdown

_SKILL_BLOCK = re.compile(
    r'^<skill name="([^"]+)" location="[^"]*">\n.*?</skill>\n*',
    re.DOTALL,
)
TITLE_LIMIT = 120
PREVIEW_LIMIT = 160
TOOL_LINE_LIMIT = 400
_READ_NOTICE = re.compile(r"\n\n\[([^\n]*)\]$")


def clean_user_text(text: str) -> tuple[str, str | None]:
    """Strip the skill body a selected skill prepends, returning its name."""
    match = _SKILL_BLOCK.match(text)
    if match is None:
        return text, None
    return text[match.end() :].lstrip("\n"), match.group(1)


def session_title(name: str | None, first_user_text: str | None) -> str:
    """A rename if there is one, else the opening words of the first question."""
    if name:
        return name
    if not first_user_text:
        return "新对话"
    text, skill = clean_user_text(first_user_text)
    collapsed = " ".join(text.split())
    if not collapsed and skill:
        collapsed = f"技能: {skill}"
    return _shorten(collapsed, TITLE_LIMIT) or "新对话"


def transcript_view(
    entries: Sequence[Entry],
    *,
    skills: Sequence[Skill] = (),
    cwd: str = "",
) -> list[dict[str, Any]]:
    """The bubbles and cards a conversation shows, oldest first."""
    results = _results_by_call(entries)
    view: list[dict[str, Any]] = []
    for entry in entries:
        item = _transcript_item(entry, results, skills, cwd)
        if item is not None:
            view.append(item)
    return view


def entry_rows(
    entries: Sequence[Entry],
    *,
    skills: Sequence[Skill] = (),
    cwd: str = "",
) -> list[dict[str, Any]]:
    """One row per entry for the drawer, including results and metadata."""
    leaf = entries[-1].id if entries else None
    rows: list[dict[str, Any]] = []
    for entry in entries:
        row = _entry_row(entry, skills, cwd)
        row["is_leaf"] = entry.id == leaf
        rows.append(row)
    return rows


def _transcript_item(
    entry: Entry,
    results: dict[str, ToolResultMessage],
    skills: Sequence[Skill],
    cwd: str,
) -> dict[str, Any] | None:
    if isinstance(entry, MessageEntry):
        message = entry.message
        if isinstance(message, UserMessage):
            text, skill = clean_user_text(content_text(message.content))
            return {
                "kind": "user",
                "id": entry.id,
                "timestamp": _stamp(entry),
                "text": text,
                "skill": skill,
                "images": _images(message.content),
                "copy_text": text,
            }
        if isinstance(message, AssistantMessage):
            return _assistant_item(entry, message, results, skills, cwd)
        return None

    if isinstance(entry, CompactionEntry):
        return {
            "kind": "compaction",
            "id": entry.id,
            "timestamp": _stamp(entry),
            "reason": entry.reason,
            "summary": entry.summary,
            "html": render_markdown(entry.summary),
            "tokens_before": entry.tokens_before,
            "tokens_after": entry.tokens_after,
            "read_files": list(entry.read_files),
            "modified_files": list(entry.modified_files),
            "copy_text": entry.summary,
        }
    if isinstance(entry, BranchSummaryEntry):
        return {
            "kind": "branch_summary",
            "id": entry.id,
            "timestamp": _stamp(entry),
            "summary": entry.summary,
            "html": render_markdown(entry.summary),
            "from_id": entry.from_id,
            "read_files": list(entry.read_files),
            "modified_files": list(entry.modified_files),
            "copy_text": entry.summary,
        }
    if isinstance(entry, ModelChangeEntry):
        return _notice(entry, "model", f"模型切换为 {entry.model}")
    if isinstance(entry, ThinkingLevelChangeEntry):
        return _notice(entry, "thinking", f"推理强度切换为 {entry.level}")
    return None


def _assistant_item(
    entry: MessageEntry,
    message: AssistantMessage,
    results: dict[str, ToolResultMessage],
    skills: Sequence[Skill],
    cwd: str,
) -> dict[str, Any]:
    calls = [
        _tool_call(call, results.get(call.id), skills, cwd)
        for call in message.tool_calls
    ]
    loaded = sorted(
        {
            call["skill"]
            for call in calls
            if call["skill"]
            and call["result"] is not None
            and not call["result"]["is_error"]
        }
    )
    return {
        "kind": "assistant",
        "id": entry.id,
        "timestamp": _stamp(entry),
        "text": message.text,
        "html": render_markdown(message.text),
        "thinking": message.thinking,
        "thinking_html": render_markdown(message.thinking),
        "tool_calls": calls,
        "loaded_skills": loaded,
        "model": message.model,
        "usage": message.usage.model_dump(mode="json"),
        "cache_hit_rate": message.usage.cache_hit_rate,
        "stop_reason": message.stop_reason,
        "error_message": message.error_message,
        "duration_ms": message.duration_ms,
        "copy_text": message.text,
    }


def _tool_call(
    call: ToolCallContent,
    result: ToolResultMessage | None,
    skills: Sequence[Skill],
    cwd: str,
) -> dict[str, Any]:
    return {
        "id": call.id,
        "name": call.name,
        "arguments": call.arguments,
        "arguments_error": call.arguments_error,
        "skill": _read_skill(call, skills, cwd),
        "result": _tool_result(result) if result is not None else None,
        "display": _tool_display(call, result),
    }


def _tool_display(
    call: ToolCallContent, result: ToolResultMessage | None
) -> dict[str, Any] | None:
    """A file-shaped view for the tools whose arguments read like a file."""
    if call.arguments_error:
        return None
    if call.name == "read":
        return _read_display(call, result)
    if call.name == "write":
        return _write_display(call)
    if call.name == "edit":
        return _edit_display(call)
    return None


def _read_display(
    call: ToolCallContent, result: ToolResultMessage | None
) -> dict[str, Any]:
    path = _string_argument(call, "path")
    offset = _int_argument(call, "offset", minimum=1) or 1
    lines: list[str] = []
    notice = None
    if result is not None and not result.is_error:
        text = content_text(result.content)
        match = _READ_NOTICE.search(text)
        if match is not None and _is_read_notice(match.group(1)):
            text = text[: match.start()]
            notice = match.group(1)
        elif text.startswith("[") and text.endswith("]"):
            inner = text[1:-1]
            if _is_read_notice(inner):
                notice = inner
                text = ""
        lines = text.splitlines()
    shown, omitted = _cap(lines)
    return {
        "kind": "read",
        "path": path,
        "start_line": offset,
        "lines": shown,
        "total_lines": len(lines),
        "omitted": omitted,
        "notice": notice,
    }


def _write_display(call: ToolCallContent) -> dict[str, Any]:
    content = call.arguments.get("content")
    if not isinstance(content, str):
        content = ""
    lines = content.splitlines()
    shown, omitted = _cap(lines)
    return {
        "kind": "write",
        "path": _string_argument(call, "path"),
        "lines": shown,
        "total_lines": len(lines),
        "omitted": omitted,
    }


def _edit_display(call: ToolCallContent) -> dict[str, Any]:
    raw_edits = call.arguments.get("edits")
    blocks: list[dict[str, Any]] = []
    added = 0
    removed = 0
    if isinstance(raw_edits, list):
        for index, raw in enumerate(raw_edits):
            if not isinstance(raw, dict):
                continue
            old = raw.get("oldText")
            new = raw.get("newText")
            if not isinstance(old, str) or not isinstance(new, str):
                continue
            rows = _diff_rows(old, new)
            block_added = sum(1 for row in rows if row["kind"] == "add")
            block_removed = sum(1 for row in rows if row["kind"] == "del")
            added += block_added
            removed += block_removed
            shown, omitted = _cap(rows)
            blocks.append(
                {
                    "index": index,
                    "rows": shown,
                    "added": block_added,
                    "removed": block_removed,
                    "omitted": omitted,
                }
            )
    return {
        "kind": "edit",
        "path": _string_argument(call, "path"),
        "blocks": blocks,
        "added": added,
        "removed": removed,
    }


def _diff_rows(old: str, new: str) -> list[dict[str, Any]]:
    """Line-level old/new rows with relative line numbers for one edit block."""
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    matcher = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    rows: list[dict[str, Any]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for offset, text in enumerate(old_lines[i1:i2]):
                rows.append(
                    {
                        "kind": "context",
                        "old": i1 + offset + 1,
                        "new": j1 + offset + 1,
                        "text": text,
                    }
                )
        elif tag == "delete":
            for offset, text in enumerate(old_lines[i1:i2]):
                rows.append(
                    {
                        "kind": "del",
                        "old": i1 + offset + 1,
                        "new": None,
                        "text": text,
                    }
                )
        elif tag == "insert":
            for offset, text in enumerate(new_lines[j1:j2]):
                rows.append(
                    {
                        "kind": "add",
                        "old": None,
                        "new": j1 + offset + 1,
                        "text": text,
                    }
                )
        elif tag == "replace":
            for offset, text in enumerate(old_lines[i1:i2]):
                rows.append(
                    {
                        "kind": "del",
                        "old": i1 + offset + 1,
                        "new": None,
                        "text": text,
                    }
                )
            for offset, text in enumerate(new_lines[j1:j2]):
                rows.append(
                    {
                        "kind": "add",
                        "old": None,
                        "new": j1 + offset + 1,
                        "text": text,
                    }
                )
    return rows


def _cap(lines: list[Any]) -> tuple[list[Any], int]:
    if len(lines) <= TOOL_LINE_LIMIT:
        return lines, 0
    return lines[:TOOL_LINE_LIMIT], len(lines) - TOOL_LINE_LIMIT


def _is_read_notice(text: str) -> bool:
    return (
        text.startswith("Showing lines")
        or text.startswith("Line ")
        or "more lines in file" in text
    )


def _string_argument(call: ToolCallContent, name: str) -> str:
    value = call.arguments.get(name)
    return value if isinstance(value, str) else ""


def _int_argument(call: ToolCallContent, name: str, *, minimum: int = 0) -> int | None:
    value = call.arguments.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= minimum else None


def _tool_result(result: ToolResultMessage) -> dict[str, Any]:
    return {
        "content": content_text(result.content),
        "is_error": result.is_error,
        "details": result.details,
        "duration_ms": result.duration_ms,
        "images": _images(result.content),
    }


def _entry_row(entry: Entry, skills: Sequence[Skill], cwd: str) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": entry.id,
        "type": entry.type,
        "timestamp": _stamp(entry),
        "title": "条目",
        "preview": "",
        "can_branch": False,
        "branch_hint": None,
    }
    if isinstance(entry, MessageEntry):
        message = entry.message
        row["role"] = message.role
        if isinstance(message, UserMessage):
            text, skill = clean_user_text(content_text(message.content))
            row["title"] = "你"
            if text:
                row["preview"] = _preview(text)
            elif image_blocks(message.content):
                row["preview"] = "图片"
            if skill:
                row["skill"] = skill
        elif isinstance(message, AssistantMessage):
            row["title"] = "AI"
            row["preview"] = _assistant_preview(message)
            row["can_branch"] = is_branch_point(entry)
            if message.tool_calls:
                row["branch_hint"] = "工具调用轮结束后才能分叉"
        elif isinstance(message, ToolResultMessage):
            row["title"] = message.tool_name
            prefix = "失败: " if message.is_error else ""
            row["preview"] = prefix + _preview(content_text(message.content))
            row["role"] = "toolResult"
    elif isinstance(entry, CompactionEntry):
        row["title"] = "上下文压缩"
        row["preview"] = _preview(entry.summary)
    elif isinstance(entry, BranchSummaryEntry):
        row["title"] = "分支摘要"
        row["preview"] = _preview(entry.summary)
    elif isinstance(entry, ModelChangeEntry):
        row["title"] = "模型"
        row["preview"] = entry.model
    elif isinstance(entry, ThinkingLevelChangeEntry):
        row["title"] = "推理强度"
        row["preview"] = entry.level
    elif isinstance(entry, SessionInfoEntry):
        row["title"] = "重命名"
        row["preview"] = entry.name
    elif isinstance(entry, ContextEditEntry):
        row["title"] = "隐藏上下文"
        row["preview"] = entry.target_id
    return row


def _assistant_preview(message: AssistantMessage) -> str:
    if message.text:
        return _preview(message.text)
    if message.thinking:
        return "思考: " + _preview(message.thinking)
    if message.tool_calls:
        names = ", ".join(call.name for call in message.tool_calls)
        return f"调用 {names}"
    if message.stop_reason == "error":
        return message.error_message or "模型请求失败"
    if message.stop_reason == "aborted":
        return "已中止"
    return ""


def _notice(entry: Entry, notice: str, text: str) -> dict[str, Any]:
    return {
        "kind": "notice",
        "notice": notice,
        "id": entry.id,
        "timestamp": _stamp(entry),
        "text": text,
    }


def _results_by_call(entries: Sequence[Entry]) -> dict[str, ToolResultMessage]:
    results: dict[str, ToolResultMessage] = {}
    for entry in entries:
        if isinstance(entry, MessageEntry) and isinstance(
            entry.message, ToolResultMessage
        ):
            results[entry.message.tool_call_id] = entry.message
    return results


def _read_skill(call: ToolCallContent, skills: Sequence[Skill], cwd: str) -> str | None:
    if call.name != "read":
        return None
    path = call.arguments.get("path")
    if not isinstance(path, str) or not path:
        return None
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path(cwd) / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    for skill in skills:
        if resolved == skill.file_path.resolve():
            return skill.name
    return None


def _images(content: Content) -> list[dict[str, str]]:
    return [
        {"mime_type": image.mime_type, "data": image.data}
        for image in image_blocks(content)
    ]


def _stamp(entry: Entry) -> str:
    return entry.timestamp.isoformat()


def _preview(text: str) -> str:
    return _shorten(" ".join(text.split()), PREVIEW_LIMIT)


def _shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


__all__ = [
    "PREVIEW_LIMIT",
    "TITLE_LIMIT",
    "clean_user_text",
    "entry_rows",
    "session_title",
    "transcript_view",
]
