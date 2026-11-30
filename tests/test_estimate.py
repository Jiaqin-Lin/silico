from math import ceil

from app.core.messages import (
    AssistantMessage,
    ImageContent,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
)
from app.llm.estimate import (
    ESTIMATED_IMAGE_CHARS,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_text_tokens,
    estimate_tools_tokens,
)


def test_text_estimate_rounds_up() -> None:
    assert estimate_text_tokens("") == 0
    # 3.5 characters per token, always rounded up.
    assert estimate_text_tokens("a" * 7) == 2
    assert estimate_text_tokens("a" * 8) == 3


def test_every_message_role_is_counted() -> None:
    assert estimate_message_tokens(SystemMessage(content="a" * 7)) == 2
    assert (
        estimate_message_tokens(UserMessage(content=[TextContent(text="a" * 7)])) == 2
    )
    assert (
        estimate_message_tokens(
            ToolResultMessage(
                tool_call_id="c1", tool_name="echo", content=[TextContent(text="a" * 7)]
            )
        )
        == 2
    )


def test_assistant_counts_thinking_text_and_tool_arguments() -> None:
    message = AssistantMessage(
        content=[
            ThinkingContent(thinking="a" * 7),
            TextContent(text="a" * 7),
            ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
        ]
    )

    chars = 7 + 7 + len("echo") + len('{"text": "a"}')

    assert estimate_message_tokens(message) == ceil(chars / 3.5)


def test_tool_specs_are_counted() -> None:
    assert estimate_tools_tokens(None) == 0
    assert estimate_tools_tokens([]) == 0
    assert estimate_tools_tokens([{"name": "echo", "description": "a" * 7}]) > 0


def test_a_whole_conversation_adds_up() -> None:
    messages = [
        SystemMessage(content="a" * 7),
        UserMessage(content=[TextContent(text="a" * 7)]),
    ]

    assert estimate_messages_tokens(messages) == 4


def test_chinese_is_counted_about_one_token_per_character() -> None:
    assert estimate_text_tokens("你好世界") == 4
    assert estimate_text_tokens("你好，世界") == 5
    # Mixed text adds both halves.
    assert estimate_text_tokens("你好" + "a" * 7) == 2 + 2


def test_an_image_costs_a_fixed_allowance() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")
    message = UserMessage(content=[TextContent(text="a" * 7), image])

    expected = 2 + ceil(ESTIMATED_IMAGE_CHARS / 3.5)

    assert estimate_message_tokens(message) == expected
