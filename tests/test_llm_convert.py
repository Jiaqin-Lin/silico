import json
from types import SimpleNamespace
from typing import Any

from app.core.messages import (
    AssistantMessage,
    CompactionSummaryMessage,
    Delta,
    ImageContent,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from app.llm.convert import (
    delta_from_chunk,
    from_litellm_chunks,
    from_litellm_response,
    to_openai_messages,
)


def test_to_openai_messages_converts_every_role() -> None:
    messages = [
        SystemMessage(content="sys"),
        UserMessage(content=[TextContent(text="hi")]),
        AssistantMessage(
            content=[
                TextContent(text="calling"),
                ToolCallContent(id="c1", name="echo", arguments={"text": "x"}),
            ],
            stop_reason="tool_use",
        ),
        ToolResultMessage(
            tool_call_id="c1", tool_name="echo", content=[TextContent(text="ok")]
        ),
        AssistantMessage(content=[TextContent(text="done")]),
    ]

    converted = to_openai_messages(messages)

    assert converted[0] == {"role": "system", "content": "sys"}
    assert converted[1] == {"role": "user", "content": "hi"}

    assert converted[2]["role"] == "assistant"
    assert converted[2]["content"] == "calling"
    assert converted[2]["tool_calls"][0]["id"] == "c1"
    assert converted[2]["tool_calls"][0]["type"] == "function"
    assert converted[2]["tool_calls"][0]["function"]["name"] == "echo"
    assert json.loads(converted[2]["tool_calls"][0]["function"]["arguments"]) == {
        "text": "x"
    }

    assert converted[3] == {
        "role": "tool",
        "tool_call_id": "c1",
        "name": "echo",
        "content": "ok",
    }
    assert converted[4] == {"role": "assistant", "content": "done"}


def test_tool_only_assistant_message_has_null_content() -> None:
    message = AssistantMessage(
        content=[ToolCallContent(id="c1", name="echo", arguments={})],
        stop_reason="tool_use",
    )

    converted = to_openai_messages([message])

    assert converted[0]["content"] is None
    assert converted[0]["tool_calls"][0]["function"]["arguments"] == "{}"


def test_empty_assistant_message_is_skipped() -> None:
    assert to_openai_messages([AssistantMessage()]) == []


def test_empty_tool_result_gets_a_placeholder() -> None:
    message = ToolResultMessage(
        tool_call_id="c1", tool_name="echo", content=[TextContent(text="")]
    )

    converted = to_openai_messages([message])

    assert converted[0]["content"] == "(no tool output)"


def make_response(
    *,
    content: str | None = "hello",
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str | None = "stop",
    usage: SimpleNamespace | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        model="fake-model",
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content, tool_calls=tool_calls or []),
            )
        ],
        usage=usage,
    )


def test_from_response_maps_text_tool_calls_and_usage() -> None:
    response = make_response(
        content="thinking",
        tool_calls=[
            SimpleNamespace(
                id="c1",
                function=SimpleNamespace(name="echo", arguments='{"text": "x"}'),
            )
        ],
        finish_reason="tool_calls",
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=SimpleNamespace(
                cached_tokens=30,
                cache_write_tokens=10,
            ),
        ),
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.stop_reason == "tool_use"
    assert message.text == "thinking"
    assert message.model == "fake-model"
    assert message.error_message is None
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0].id == "c1"
    assert message.tool_calls[0].arguments == {"text": "x"}
    assert message.tool_calls[0].arguments_error is None

    # Cached tokens are subtracted from prompt tokens, then added back to total.
    assert message.usage.input_tokens == 60
    assert message.usage.output_tokens == 20
    assert message.usage.cache_read_tokens == 30
    assert message.usage.cache_write_tokens == 10
    assert message.usage.total_tokens == 120
    assert message.usage.cost_usd is None


def test_cached_tokens_are_subtracted_from_openai_prompt_tokens() -> None:
    response = make_response(
        usage=SimpleNamespace(
            prompt_tokens=2006,
            completion_tokens=300,
            prompt_tokens_details=SimpleNamespace(cached_tokens=1920),
        )
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.usage.input_tokens == 86
    assert message.usage.cache_read_tokens == 1920
    assert message.usage.cache_write_tokens == 0
    assert message.usage.total_tokens == 2306


def test_deepseek_cache_hits_are_subtracted_from_prompt_tokens() -> None:
    response = make_response(
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_cache_hit_tokens=70,
            prompt_cache_miss_tokens=30,
        )
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.usage.input_tokens == 30
    assert message.usage.cache_read_tokens == 70
    assert message.usage.cache_write_tokens == 0
    assert message.usage.total_tokens == 120


def test_cache_creation_tokens_are_read_from_the_anthropic_field() -> None:
    response = make_response(
        usage=SimpleNamespace(
            prompt_tokens=100,
            completion_tokens=20,
            prompt_tokens_details=SimpleNamespace(cached_tokens=30),
            cache_creation_input_tokens=10,
        )
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.usage.input_tokens == 60
    assert message.usage.cache_read_tokens == 30
    assert message.usage.cache_write_tokens == 10
    assert message.usage.total_tokens == 120


def test_invalid_tool_arguments_are_kept_as_an_error() -> None:
    response = make_response(
        tool_calls=[
            SimpleNamespace(
                id="c1",
                function=SimpleNamespace(name="echo", arguments="{not json"),
            )
        ],
        finish_reason="tool_calls",
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.stop_reason == "tool_use"
    assert message.tool_calls[0].arguments == {}
    assert message.tool_calls[0].arguments_error is not None
    assert "not valid JSON" in message.tool_calls[0].arguments_error


def test_missing_tool_call_id_is_generated() -> None:
    response = make_response(
        tool_calls=[
            SimpleNamespace(
                id=None,
                function=SimpleNamespace(name="echo", arguments="{}"),
            )
        ],
        finish_reason="tool_calls",
    )

    message = from_litellm_response(response, requested_model="requested")

    assert message.tool_calls[0].id == "call_0"


def test_content_filter_becomes_an_error() -> None:
    message = from_litellm_response(
        make_response(finish_reason="content_filter"),
        requested_model="requested",
    )

    assert message.stop_reason == "error"
    assert message.error_message == "Provider finish_reason: content_filter"


def test_unknown_finish_reason_becomes_an_error() -> None:
    message = from_litellm_response(
        make_response(finish_reason="something_new"),
        requested_model="requested",
    )

    assert message.stop_reason == "error"
    assert message.error_message == "Provider finish_reason: something_new"


def test_no_choices_becomes_an_error() -> None:
    response = SimpleNamespace(model="fake", choices=[], usage=None)

    message = from_litellm_response(response, requested_model="requested")

    assert message.stop_reason == "error"
    assert message.error_message == "provider returned no choices"


def test_usage_addition_keeps_known_cost() -> None:
    first = Usage(input_tokens=1, output_tokens=2, total_tokens=3)
    second = Usage(
        input_tokens=10,
        output_tokens=20,
        cache_read_tokens=5,
        total_tokens=35,
        cost_usd=0.25,
    )

    total = first + second

    assert total.input_tokens == 11
    assert total.output_tokens == 22
    assert total.cache_read_tokens == 5
    assert total.total_tokens == 38
    assert total.cost_usd == 0.25


def test_reasoning_content_becomes_a_thinking_block() -> None:
    response = make_response(content="answer")
    response.choices[0].message.reasoning_content = "step one, step two"

    message = from_litellm_response(response, requested_model="requested")

    assert [block.type for block in message.content] == ["thinking", "text"]
    assert message.thinking == "step one, step two"
    assert message.text == "answer"


def test_thinking_is_not_sent_back() -> None:
    message = AssistantMessage(
        content=[
            ThinkingContent(thinking="private reasoning"),
            TextContent(text="public answer"),
        ]
    )

    converted = to_openai_messages([message])

    assert converted == [{"role": "assistant", "content": "public answer"}]


def make_chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
    model: str = "fake-model",
) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=content,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
    )
    return SimpleNamespace(
        model=model,
        choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)],
        usage=usage,
    )


def test_chunks_are_merged_into_one_message() -> None:
    chunks = [
        make_chunk(reasoning="think "),
        make_chunk(reasoning="first"),
        make_chunk(content="he"),
        make_chunk(content="llo"),
        make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id="c1",
                    function=SimpleNamespace(name="echo", arguments='{"text": '),
                )
            ]
        ),
        make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id=None,
                    function=SimpleNamespace(name=None, arguments='"x"}'),
                )
            ]
        ),
        make_chunk(
            finish_reason="tool_calls",
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=4),
        ),
    ]

    message = from_litellm_chunks(chunks, requested_model="requested")

    assert message.stop_reason == "tool_use"
    assert message.thinking == "think first"
    assert message.text == "hello"
    assert message.tool_calls[0].id == "c1"
    assert message.tool_calls[0].name == "echo"
    assert message.tool_calls[0].arguments == {"text": "x"}
    assert message.tool_calls[0].arguments_error is None
    assert message.usage.output_tokens == 4
    assert message.usage.total_tokens == 14


def test_streamed_reasoning_is_kept_alongside_the_tool_call() -> None:
    chunks = [
        make_chunk(reasoning="weigh options"),
        make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id="toolu_1",
                    function=SimpleNamespace(
                        name="get_current_weather",
                        arguments='{"location": "Paris"}',
                    ),
                )
            ],
            finish_reason="tool_calls",
            usage=SimpleNamespace(
                prompt_tokens=100,
                completion_tokens=20,
                prompt_tokens_details=SimpleNamespace(cached_tokens=40),
            ),
        ),
    ]

    message = from_litellm_chunks(chunks, requested_model="some-model")
    converted = to_openai_messages([message])[0]

    assert message.stop_reason == "tool_use"
    assert message.thinking == "weigh options"
    assert message.usage.cache_read_tokens == 40
    assert "thinking_blocks" not in converted
    assert converted["tool_calls"][0]["function"]["name"] == "get_current_weather"


def test_broken_tool_arguments_in_a_stream_are_reported() -> None:
    chunks = [
        make_chunk(
            tool_calls=[
                SimpleNamespace(
                    index=0,
                    id="c1",
                    function=SimpleNamespace(name="echo", arguments="{oops"),
                )
            ],
            finish_reason="tool_calls",
        )
    ]

    message = from_litellm_chunks(chunks, requested_model="requested")

    assert message.stop_reason == "tool_use"
    assert message.tool_calls[0].arguments == {}
    assert message.tool_calls[0].arguments_error is not None


def test_delta_from_chunk_returns_only_visible_text() -> None:
    assert delta_from_chunk(make_chunk(content="hi")) == Delta(kind="text", text="hi")
    assert delta_from_chunk(make_chunk(reasoning="hm")) == Delta(
        kind="thinking", text="hm"
    )
    assert delta_from_chunk(make_chunk(content="")) is None
    assert delta_from_chunk(make_chunk()) is None


def test_a_summary_reaches_the_model_as_a_user_message() -> None:
    summary = CompactionSummaryMessage(
        summary="## Goal\nShip the thing.", tokens_before=10, first_kept_entry_id="u1"
    )

    converted = to_openai_messages([SystemMessage(content="prompt"), summary])

    assert converted[1]["role"] == "user"
    assert "compacted into the following summary" in converted[1]["content"]
    assert "<summary>" in converted[1]["content"]
    assert "Ship the thing." in converted[1]["content"]


def test_a_user_image_becomes_a_data_url() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    converted = to_openai_messages(
        [UserMessage(content=[TextContent(text="look"), image])]
    )

    assert converted == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,aGVsbG8="},
                },
            ],
        }
    ]


def test_a_text_only_model_gets_a_placeholder_instead_of_the_image() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    converted = to_openai_messages(
        [UserMessage(content=[TextContent(text="look"), image])],
        images="placeholder",
    )

    assert converted == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {
                    "type": "text",
                    "text": "(image omitted: model does not support images)",
                },
            ],
        }
    ]


def test_a_tool_image_follows_the_tool_results_in_a_user_message() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    converted = to_openai_messages(
        [
            ToolResultMessage(
                tool_call_id="c1", tool_name="read", content=[TextContent(text="note")]
            ),
            ToolResultMessage(
                tool_call_id="c2",
                tool_name="read",
                content=[TextContent(text="picture"), image],
            ),
        ]
    )

    assert converted[0]["role"] == "tool"
    assert converted[0]["content"] == "note"
    assert converted[1] == {
        "role": "tool",
        "tool_call_id": "c2",
        "name": "read",
        "content": "picture",
    }
    assert converted[2]["role"] == "user"
    assert converted[2]["content"][0]["text"] == "Attached image(s) from tool result:"
    assert converted[2]["content"][1]["image_url"]["url"] == (
        "data:image/png;base64,aGVsbG8="
    )


def test_a_text_only_model_gets_a_tool_image_placeholder() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    converted = to_openai_messages(
        [
            ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="picture"), image],
            )
        ],
        images="placeholder",
    )

    assert converted == [
        {
            "role": "tool",
            "tool_call_id": "c1",
            "name": "read",
            "content": "picture\n(tool image omitted: model does not support images)",
        }
    ]


def test_an_image_only_tool_result_points_at_the_following_message() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    converted = to_openai_messages(
        [ToolResultMessage(tool_call_id="c1", tool_name="read", content=[image])]
    )

    assert converted[0]["content"] == "(image attached after the tool results)"
    assert converted[1]["content"][1]["type"] == "image_url"
