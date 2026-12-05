"""The window's two views: the transcript bubbles and the entry drawer."""

from __future__ import annotations

from pathlib import Path

from app.agent.skills import Skill
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.store import MessageEntry
from app.ui.view import (
    TITLE_LIMIT,
    clean_user_text,
    entry_rows,
    session_title,
    transcript_view,
)


def _entry(message, entry_id: str) -> MessageEntry:  # type: ignore[no-untyped-def]
    return MessageEntry.of(message, entry_id=entry_id)


def _user(text: str, entry_id: str = "u1") -> MessageEntry:
    return _entry(UserMessage(content=[TextContent(text=text)]), entry_id)


def _assistant(
    *content: TextContent | ThinkingContent | ToolCallContent,
    entry_id: str = "a1",
) -> MessageEntry:
    return _entry(AssistantMessage(content=list(content), model="fake"), entry_id)


def _result(
    call_id: str,
    name: str,
    text: str,
    *,
    is_error: bool = False,
    entry_id: str = "r1",
) -> MessageEntry:
    return _entry(
        ToolResultMessage(
            tool_call_id=call_id,
            tool_name=name,
            content=[TextContent(text=text)],
            is_error=is_error,
            duration_ms=12,
        ),
        entry_id,
    )


def _skill(tmp_path: Path) -> Skill:
    path = tmp_path / "explore" / "SKILL.md"
    path.parent.mkdir()
    path.write_text("---\nname: explore\n---\n", encoding="utf-8")
    return Skill(
        name="explore-code",
        description="Look around",
        file_path=path,
        base_dir=path.parent,
    )


def test_clean_user_text_removes_only_the_selected_skill_block() -> None:
    text, skill = clean_user_text(
        '<skill name="explore-code" location="/skills/SKILL.md">\n'
        "the skill body\n"
        "</skill>\n\n"
        "where is the entry point?"
    )

    assert skill == "explore-code"
    assert text == "where is the entry point?"


def test_clean_user_text_leaves_ordinary_text_alone() -> None:
    text, skill = clean_user_text("what does this file do?")

    assert text == "what does this file do?"
    assert skill is None


def test_session_title_prefers_a_rename_over_the_first_question() -> None:
    assert session_title("新的名字", "first question") == "新的名字"


def test_session_title_uses_the_first_question_when_there_is_no_rename() -> None:
    assert session_title(None, "  what   is  this?\n") == "what is this?"


def test_session_title_uses_the_skill_name_when_only_a_skill_was_loaded() -> None:
    title = session_title(
        None,
        '<skill name="explore-code" location="/s/SKILL.md">\nbody\n</skill>\n',
    )

    assert title == "技能: explore-code"


def test_session_title_is_shortened_to_its_limit() -> None:
    title = session_title(None, "a" * (TITLE_LIMIT + 20))

    assert len(title) == TITLE_LIMIT
    assert title.endswith("…")


def test_empty_session_gets_a_neutral_title() -> None:
    assert session_title(None, None) == "新对话"
    assert session_title(None, "   ") == "新对话"


def test_user_bubble_strips_the_skill_body_but_keeps_the_badge() -> None:
    view = transcript_view(
        [
            _user(
                '<skill name="explore-code" location="/s/SKILL.md">\n'
                "body\n"
                "</skill>\n\n"
                "find the entry point"
            )
        ]
    )

    assert view[0]["kind"] == "user"
    assert view[0]["text"] == "find the entry point"
    assert view[0]["skill"] == "explore-code"


def test_tool_result_is_attached_to_its_call_instead_of_a_separate_bubble() -> None:
    call = ToolCallContent(id="call-1", name="echo", arguments={"text": "hi"})
    view = transcript_view(
        [
            _assistant(call),
            _result("call-1", "echo", "echo: hi"),
        ]
    )

    assert len(view) == 1
    assert view[0]["kind"] == "assistant"
    assert view[0]["tool_calls"][0]["result"]["content"] == "echo: hi"
    assert view[0]["tool_calls"][0]["result"]["is_error"] is False


def test_assistant_without_tool_calls_is_a_branch_point() -> None:
    rows = entry_rows([_user("hello"), _assistant(TextContent(text="hi"))])

    assert rows[1]["can_branch"] is True
    assert rows[1]["branch_hint"] is None


def test_assistant_with_tool_calls_is_not_a_branch_point_yet() -> None:
    call = ToolCallContent(id="call-1", name="echo", arguments={})
    rows = entry_rows([_assistant(call), _result("call-1", "echo", "ok")])

    assert rows[0]["can_branch"] is False
    assert rows[0]["branch_hint"] == "工具调用轮结束后才能分叉"


def test_reading_a_skill_file_marks_the_skill_as_loaded(tmp_path: Path) -> None:
    skill = _skill(tmp_path)
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": str(skill.file_path)},
    )
    view = transcript_view(
        [_assistant(call), _result("call-1", "read", "skill body")],
        skills=[skill],
        cwd=str(tmp_path),
    )

    assert view[0]["tool_calls"][0]["skill"] == "explore-code"
    assert view[0]["loaded_skills"] == ["explore-code"]


def test_failed_read_does_not_count_as_loading_a_skill(tmp_path: Path) -> None:
    skill = _skill(tmp_path)
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": str(skill.file_path)},
    )
    view = transcript_view(
        [
            _assistant(call),
            _result("call-1", "read", "permission denied", is_error=True),
        ],
        skills=[skill],
        cwd=str(tmp_path),
    )

    assert view[0]["tool_calls"][0]["skill"] == "explore-code"
    assert view[0]["loaded_skills"] == []


def test_read_display_uses_offset_as_the_first_line_number() -> None:
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": "app.py", "offset": 12},
    )
    view = transcript_view(
        [
            _assistant(call),
            _result(
                "call-1",
                "read",
                "line twelve\nline thirteen\n\n"
                "[Showing lines 12-13 of 40. Use offset=14 to continue.]",
            ),
        ]
    )

    display = view[0]["tool_calls"][0]["display"]
    assert display["kind"] == "read"
    assert display["start_line"] == 12
    assert display["lines"] == ["line twelve", "line thirteen"]
    assert display["total_lines"] == 2
    assert display["notice"].startswith("Showing lines 12-13")


def test_read_display_keeps_the_head_and_reports_lines_it_could_not_show() -> None:
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": "big.py"},
    )
    body = "\n".join(f"line {number}" for number in range(1, 406))
    view = transcript_view(
        [_assistant(call), _result("call-1", "read", body)],
    )

    display = view[0]["tool_calls"][0]["display"]
    assert len(display["lines"]) == 400
    assert display["total_lines"] == 405
    assert display["omitted"] == 5
    assert display["lines"][0] == "line 1"
    assert display["lines"][-1] == "line 400"


def test_read_error_still_produces_an_empty_file_shape() -> None:
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": "missing.py"},
    )
    view = transcript_view(
        [
            _assistant(call),
            _result("call-1", "read", "file not found", is_error=True),
        ]
    )

    display = view[0]["tool_calls"][0]["display"]
    assert display["lines"] == []
    assert display["start_line"] == 1
    assert view[0]["tool_calls"][0]["result"]["is_error"] is True


def test_write_display_splits_the_argument_into_numbered_lines() -> None:
    call = ToolCallContent(
        id="call-1",
        name="write",
        arguments={"path": "notes.md", "content": "one\ntwo\n"},
    )
    view = transcript_view([_assistant(call), _result("call-1", "write", "ok")])

    display = view[0]["tool_calls"][0]["display"]
    assert display["kind"] == "write"
    assert display["lines"] == ["one", "two"]
    assert display["total_lines"] == 2
    assert display["omitted"] == 0


def test_edit_display_has_a_diff_with_old_and_new_line_numbers() -> None:
    call = ToolCallContent(
        id="call-1",
        name="edit",
        arguments={
            "path": "app.py",
            "edits": [{"oldText": "a\nb\nc", "newText": "a\nB\nc"}],
        },
    )
    view = transcript_view([_assistant(call), _result("call-1", "edit", "ok")])

    display = view[0]["tool_calls"][0]["display"]
    rows = display["blocks"][0]["rows"]
    assert display["added"] == 1
    assert display["removed"] == 1
    assert [(row["kind"], row["old"], row["new"]) for row in rows] == [
        ("context", 1, 1),
        ("del", 2, None),
        ("add", None, 2),
        ("context", 3, 3),
    ]
    assert rows[1]["text"] == "b"
    assert rows[2]["text"] == "B"


def test_edit_display_counts_every_block_and_can_omit_long_diffs() -> None:
    old = "\n".join(f"old {number}" for number in range(405))
    new = "\n".join(f"new {number}" for number in range(405))
    call = ToolCallContent(
        id="call-1",
        name="edit",
        arguments={
            "path": "app.py",
            "edits": [
                {"oldText": "a", "newText": "b"},
                {"oldText": old, "newText": new},
            ],
        },
    )
    view = transcript_view([_assistant(call), _result("call-1", "edit", "ok")])

    display = view[0]["tool_calls"][0]["display"]
    assert len(display["blocks"]) == 2
    assert display["added"] == 1 + 405
    assert display["removed"] == 1 + 405
    assert len(display["blocks"][1]["rows"]) == 400
    assert display["blocks"][1]["omitted"] == 410


def test_arguments_that_fail_to_parse_do_not_get_a_file_shape() -> None:
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={},
        arguments_error="path is required",
    )
    view = transcript_view([_assistant(call)])

    assert view[0]["tool_calls"][0]["display"] is None
    assert view[0]["tool_calls"][0]["arguments_error"] == "path is required"


def test_images_are_kept_as_data_for_the_page() -> None:
    image = ImageContent(mime_type="image/png", data="aGVsbG8=")
    view = transcript_view([_user_with_image(image)])

    assert view[0]["images"] == [{"mime_type": "image/png", "data": "aGVsbG8="}]


def _user_with_image(image: ImageContent) -> MessageEntry:
    return _entry(
        UserMessage(content=[TextContent(text="look"), image]),
        "u1",
    )


def test_read_display_keeps_a_standalone_notice_out_of_the_code_lines() -> None:
    call = ToolCallContent(
        id="call-1",
        name="read",
        arguments={"path": "huge.min.js"},
    )
    view = transcript_view(
        [
            _assistant(call),
            _result(
                "call-1",
                "read",
                "[Line 1 is 2.1 MB, exceeds 128 KB limit.]",
            ),
        ]
    )

    display = view[0]["tool_calls"][0]["display"]
    assert display["lines"] == []
    assert display["notice"].startswith("Line 1 is")
