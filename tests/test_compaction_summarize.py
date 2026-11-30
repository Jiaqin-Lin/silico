"""Summary prompts: what the model is asked, and when a turn needs a retry."""

from __future__ import annotations

import asyncio

from app.agent.compaction import Preparation, needs_recovery, summarize
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    content_text,
)
from tests.fakes import FakeLLM, assistant, declared_registry
from tests.helpers import SUMMARY


def test_the_summary_prompt_serializes_the_conversation() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                UserMessage(content=[TextContent(text="read the file")]),
                AssistantMessage(
                    content=[
                        TextContent(text="reading"),
                        ToolCallContent(id="c1", name="read", arguments={"path": "a"}),
                    ],
                    model="m",
                ),
                ToolResultMessage(
                    tool_call_id="c1",
                    tool_name="read",
                    content=[TextContent(text="x" * 2500)],
                ),
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        await summarize(llm, preparation, model=llm.model)

        request = llm.requests[0]
        assert request["tools"] is None
        assert request["messages"][0].role == "system"
        assert "summarization assistant" in request["messages"][0].content
        prompt = content_text(request["messages"][1].content)
        assert "<conversation>" in prompt
        assert "[User]: read the file" in prompt
        assert '[Assistant tool calls]: read(path="a")' in prompt
        assert "more characters truncated" in prompt
        assert "<previous-summary>" not in prompt
        assert "Additional focus" not in prompt

    asyncio.run(scenario())


def test_custom_instructions_focus_an_update() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[UserMessage(content=[TextContent(text="hello")])],
            first_kept_entry_id="u1",
            previous_summary=SUMMARY,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text="## Goal\nstill shipping"))])

        await summarize(
            llm, preparation, model=llm.model, instructions="the failing tests"
        )

        prompt = content_text(llm.requests[0]["messages"][1].content)
        assert "<previous-summary>" in prompt
        assert "PRESERVE all existing information" in prompt
        assert prompt.endswith("Additional focus: the failing tests")

    asyncio.run(scenario())


def test_the_summary_lists_the_files_the_dropped_tools_touched() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                UserMessage(content=[TextContent(text="work on the files")]),
                AssistantMessage(
                    content=[
                        ToolCallContent(
                            id="c1", name="look", arguments={"path": "a.txt"}
                        ),
                        ToolCallContent(
                            id="c2", name="change", arguments={"path": "b.txt"}
                        ),
                    ],
                    model="m",
                ),
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        result = await summarize(
            llm,
            preparation,
            model=llm.model,
            tools=declared_registry().select(["look", "change"]),
        )

        assert result.text == (
            f"{SUMMARY}\n\n"
            "<read-files>\na.txt\n</read-files>\n\n"
            "<modified-files>\nb.txt\n</modified-files>"
        )
        assert result.read_files == ("a.txt",)
        assert result.modified_files == ("b.txt",)

    asyncio.run(scenario())


def test_file_tracking_comes_from_the_declaration_not_the_tool_name() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                AssistantMessage(
                    content=[
                        # Calls a familiar name, but its tool declares nothing.
                        ToolCallContent(
                            id="c1", name="read", arguments={"path": "guessed.txt"}
                        ),
                        ToolCallContent(
                            id="c2", name="look", arguments={"path": "declared.txt"}
                        ),
                    ],
                    model="m",
                )
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        result = await summarize(
            llm,
            preparation,
            model=llm.model,
            tools=declared_registry().select(["look"]),
        )

        assert result.read_files == ("declared.txt",)
        assert "guessed.txt" not in result.text

    asyncio.run(scenario())


def test_a_second_summary_carries_the_first_ones_files() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[UserMessage(content=[TextContent(text="the next turns")])],
            first_kept_entry_id="u2",
            previous_summary=SUMMARY,
            tokens_before=10,
            previous_read_files=("old.txt", "changed.txt"),
            previous_modified_files=("changed.txt",),
        )
        llm = FakeLLM([assistant(TextContent(text="## Goal\nstill shipping"))])

        result = await summarize(llm, preparation, model=llm.model)

        assert result.read_files == ("old.txt",)
        assert result.modified_files == ("changed.txt",)
        assert "<read-files>\nold.txt\n</read-files>" in result.text
        assert "<modified-files>\nchanged.txt\n</modified-files>" in result.text

    asyncio.run(scenario())


def test_a_length_stop_below_the_output_limit_needs_recovery() -> None:
    truncated = assistant(stop_reason="length", usage=Usage(output_tokens=10))
    at_limit = assistant(stop_reason="length", usage=Usage(output_tokens=100))
    with_calls = assistant(
        ToolCallContent(id="c1", name="echo", arguments={"text": "x"}),
        stop_reason="length",
        usage=Usage(output_tokens=10),
    )

    assert needs_recovery(truncated, 100) is True
    assert needs_recovery(at_limit, 100) is False
    assert needs_recovery(with_calls, 100) is False
    assert needs_recovery(assistant(TextContent(text="fine")), 100) is False


def test_the_summary_prompt_does_not_carry_image_payloads() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                UserMessage(
                    content=[
                        TextContent(text="what is this"),
                        ImageContent(data="c2VjcmV0", mime_type="image/png"),
                    ]
                ),
                ToolResultMessage(
                    tool_call_id="c1",
                    tool_name="read",
                    content=[
                        TextContent(text="a picture"),
                        ImageContent(data="c2VjcmV0", mime_type="image/png"),
                    ],
                ),
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        await summarize(llm, preparation, model=llm.model)

        prompt = content_text(llm.requests[0]["messages"][1].content)
        assert "what is this" in prompt
        assert "a picture" in prompt
        assert "c2VjcmV0" not in prompt

    asyncio.run(scenario())
