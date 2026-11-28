"""Summary prompts: what the model is asked, and when a turn needs a retry."""

from __future__ import annotations

import asyncio

from app.agent.compaction import Preparation, needs_recovery, summarize
from app.core.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from tests.fakes import FakeLLM, assistant
from tests.helpers import SUMMARY


def test_the_summary_prompt_serializes_the_conversation() -> None:
    async def scenario() -> None:
        preparation = Preparation(
            messages=[
                UserMessage(content="read the file"),
                AssistantMessage(
                    content=[
                        TextContent(text="reading"),
                        ToolCallContent(id="c1", name="read", arguments={"path": "a"}),
                    ],
                    model="m",
                ),
                ToolResultMessage(
                    tool_call_id="c1", tool_name="read", content="x" * 2500
                ),
            ],
            first_kept_entry_id="u1",
            previous_summary=None,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text=SUMMARY))])

        await summarize(llm, preparation)

        request = llm.requests[0]
        assert request["tools"] is None
        assert request["messages"][0].role == "system"
        assert "summarization assistant" in request["messages"][0].content
        prompt = request["messages"][1].content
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
            messages=[UserMessage(content="hello")],
            first_kept_entry_id="u1",
            previous_summary=SUMMARY,
            tokens_before=10,
        )
        llm = FakeLLM([assistant(TextContent(text="## Goal\nstill shipping"))])

        await summarize(llm, preparation, instructions="the failing tests")

        prompt = llm.requests[0]["messages"][1].content
        assert "<previous-summary>" in prompt
        assert "PRESERVE all existing information" in prompt
        assert prompt.endswith("Additional focus: the failing tests")

    asyncio.run(scenario())

def test_a_length_stop_below_the_output_limit_needs_recovery() -> None:
    truncated = assistant(
        stop_reason="length", usage=Usage(output_tokens=10)
    )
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
