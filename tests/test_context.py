"""The context transform: prompt first, aborted answers out, whole rounds only."""

from __future__ import annotations

import asyncio

from app.agent.context import context_messages, transform_context
from app.core.messages import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    content_text,
)


def complete_round() -> list[object]:
    return [
        SystemMessage(content="stale prompt"),
        UserMessage(content=[TextContent(text="read it")]),
        AssistantMessage(
            content=[ToolCallContent(id="c1", name="read", arguments={"path": "a"})]
        ),
        ToolResultMessage(
            tool_call_id="c1", tool_name="read", content=[TextContent(text="x")]
        ),
    ]


def test_the_prompt_comes_first_and_stored_prompts_are_dropped() -> None:
    async def scenario() -> None:
        transform = transform_context("the prompt")

        messages = await transform(complete_round())

        assert messages[0].role == "system"
        assert messages[0].content == "the prompt"
        assert [message.role for message in messages[1:]] == [
            "user",
            "assistant",
            "toolResult",
        ]

    asyncio.run(scenario())


def test_an_aborted_answer_is_left_out() -> None:
    async def scenario() -> None:
        transform = transform_context("the prompt")
        aborted = AssistantMessage(
            content=[TextContent(text="half an ans")], stop_reason="aborted"
        )

        messages = await transform(
            [UserMessage(content=[TextContent(text="go")]), aborted]
        )

        assert [message.role for message in messages] == ["system", "user"]

    asyncio.run(scenario())


def test_a_call_without_its_result_is_left_out() -> None:
    async def scenario() -> None:
        transform = transform_context("the prompt")
        half = AssistantMessage(
            content=[ToolCallContent(id="c1", name="read", arguments={"path": "a"})]
        )

        messages = await transform(
            [UserMessage(content=[TextContent(text="go")]), half]
        )

        assert [message.role for message in messages] == ["system", "user"]

    asyncio.run(scenario())


def test_the_stored_context_uses_the_same_rule_without_a_prompt() -> None:
    messages = context_messages(complete_round())

    assert [message.role for message in messages] == [
        "user",
        "assistant",
        "toolResult",
    ]


def test_two_questions_in_a_row_are_merged_for_the_model() -> None:
    messages = context_messages(
        [
            UserMessage(content=[TextContent(text="first")]),
            UserMessage(content=[TextContent(text="second")]),
        ]
    )

    assert len(messages) == 1
    assert content_text(messages[0].content) == "first\n\nsecond"


def test_the_transform_filters_and_merges_in_the_same_pass() -> None:
    async def scenario() -> None:
        transform = transform_context("the prompt")
        aborted = AssistantMessage(
            content=[TextContent(text="half")], stop_reason="aborted"
        )

        messages = await transform(
            [
                UserMessage(content=[TextContent(text="first")]),
                aborted,
                UserMessage(content=[TextContent(text="second")]),
            ]
        )

        assert [message.role for message in messages] == ["system", "user"]
        assert content_text(messages[1].content) == "first\n\nsecond"

    asyncio.run(scenario())


def test_merging_two_user_turns_keeps_both_images() -> None:
    first = ImageContent(data="Zmlyc3Q=", mime_type="image/png")
    second = ImageContent(data="c2Vjb25k", mime_type="image/png")

    messages = context_messages(
        [
            UserMessage(content=[TextContent(text="first"), first]),
            UserMessage(content=[TextContent(text="second"), second]),
        ]
    )

    assert len(messages) == 1
    blocks = messages[0].content
    assert [block.type for block in blocks] == [
        "text",
        "image",
        "text",
        "text",
        "image",
    ]
    assert blocks[1].data == "Zmlyc3Q="
    assert blocks[4].data == "c2Vjb25k"
