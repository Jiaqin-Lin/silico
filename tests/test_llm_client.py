import asyncio
from types import SimpleNamespace
from typing import Any

import litellm
import pytest

from app.core.llm import ModelInfo
from app.core.messages import ImageContent, SystemMessage, TextContent, UserMessage
from app.llm import (
    ConfigError,
    LLMClient,
    LLMConfig,
    ProviderConfig,
)

PROVIDERS = {"fake": ProviderConfig(name="fake", requires_key=False)}
MODELS = {
    "fake/configured-model": ModelInfo(input=("text", "image")),
    "fake/o3": ModelInfo(input=("text",)),
    "deepseek/deepseek-chat": ModelInfo(input=("text",)),
    "openai/gpt-4o-mini": ModelInfo(input=("text", "image")),
}


def fake_config(**overrides: Any) -> LLMConfig:
    """A config for the keyless `fake` provider, so no test reaches the network."""
    return LLMConfig(
        model="fake/configured-model",
        providers=PROVIDERS,
        models=MODELS,
        **overrides,
    )


def fake_response() -> SimpleNamespace:
    return SimpleNamespace(
        model="fake-model",
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content="hello", tool_calls=[]),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
    )


def test_complete_sends_the_expected_request(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(
        LLMConfig(
            model="fake/configured-model",
            providers={
                "fake": ProviderConfig(
                    name="fake",
                    api_key="key",
                    base_url="https://example.invalid",
                )
            },
            models=MODELS,
            temperature=0.2,
            max_retries=0,
        )
    )

    async def scenario() -> None:
        message = await client.complete(
            [
                SystemMessage(content="sys"),
                UserMessage(content=[TextContent(text="hi")]),
            ],
            tools=[
                {
                    "type": "function",
                    "function": {"name": "echo", "description": "", "parameters": {}},
                }
            ],
            model="fake/configured-model",
            temperature=0.5,
            max_tokens=100,
        )

        assert message.text == "hello"
        assert message.stop_reason == "stop"
        assert message.usage.total_tokens == 10

    asyncio.run(scenario())

    assert captured["model"] == "fake/configured-model"
    assert captured["api_key"] == "key"
    assert captured["base_url"] == "https://example.invalid"
    assert captured["temperature"] == 0.5
    assert captured["max_tokens"] == 100
    assert captured["num_retries"] == 0
    assert captured["tool_choice"] == "auto"
    assert captured["messages"][0] == {"role": "system", "content": "sys"}
    assert captured["messages"][1] == {"role": "user", "content": "hi"}


def test_complete_without_tools_omits_tool_choice(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete([UserMessage(content=[TextContent(text="hi")])])

    asyncio.run(scenario())

    assert captured["tools"] is None
    assert captured["tool_choice"] is None
    assert captured["model"] == "fake/configured-model"


def test_complete_turns_exceptions_into_an_error_message(monkeypatch: Any) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise RuntimeError("network down")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        message = await client.complete([UserMessage(content=[TextContent(text="hi")])])

        assert message.stop_reason == "error"
        assert message.error_message == "RuntimeError: network down"
        assert message.content == []
        assert message.duration_ms is not None

    asyncio.run(scenario())


def stream_chunk(
    *,
    content: str | None = None,
    reasoning: str | None = None,
    finish_reason: str | None = None,
    usage: Any = None,
) -> SimpleNamespace:
    delta = SimpleNamespace(
        content=content, reasoning_content=reasoning, tool_calls=None
    )
    return SimpleNamespace(
        model="fake-model",
        choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)],
        usage=usage,
    )


def test_streaming_reports_deltas_and_returns_the_whole_message(
    monkeypatch: Any,
) -> None:
    captured: dict[str, Any] = {}
    chunks = [
        stream_chunk(reasoning="thinking "),
        stream_chunk(reasoning="hard"),
        stream_chunk(content="hel"),
        stream_chunk(content="lo"),
        stream_chunk(
            finish_reason="stop",
            usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2),
        ),
    ]

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)

        async def iterate() -> Any:
            for chunk in chunks:
                yield chunk

        return iterate()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))
    seen: list[tuple[str, str]] = []

    async def on_delta(delta: Any) -> None:
        seen.append((delta.kind, delta.text))

    async def scenario() -> None:
        message = await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], on_delta=on_delta
        )

        assert message.text == "hello"
        assert message.thinking == "thinking hard"
        assert message.stop_reason == "stop"
        assert message.usage.total_tokens == 7

    asyncio.run(scenario())

    assert seen == [
        ("thinking", "thinking "),
        ("thinking", "hard"),
        ("text", "hel"),
        ("text", "lo"),
    ]
    assert captured["stream"] is True
    assert captured["stream_options"] == {"include_usage": True}


def test_a_stream_that_breaks_keeps_what_arrived(monkeypatch: Any) -> None:
    class Broken:
        def __aiter__(self) -> Any:
            async def iterate() -> Any:
                yield stream_chunk(content="par")
                raise RuntimeError("connection dropped")

            return iterate()

    async def fake_acompletion(**kwargs: Any) -> Any:
        return Broken()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        message = await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], on_delta=lambda delta: None
        )

        assert message.text == "par"
        assert message.stop_reason == "error"
        assert message.error_message == "RuntimeError: connection dropped"

    asyncio.run(scenario())


def test_a_stream_that_breaks_before_any_chunk_is_a_plain_error(
    monkeypatch: Any,
) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise RuntimeError("no route")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        message = await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], on_delta=lambda delta: None
        )

        assert message.content == []
        assert message.stop_reason == "error"
        assert message.error_message == "RuntimeError: no route"

    asyncio.run(scenario())


def test_without_a_delta_handler_the_request_does_not_stream(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete([UserMessage(content=[TextContent(text="hi")])])

    asyncio.run(scenario())

    assert "stream" not in captured
    assert "stream_options" not in captured


def test_missing_usage_is_estimated_and_marked(monkeypatch: Any) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        response = fake_response()
        response.usage = None
        return response

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        message = await client.complete(
            [UserMessage(content=[TextContent(text="a" * 70)])]
        )

        assert message.usage.estimated is True
        assert message.usage.input_tokens == 20
        assert message.usage.output_tokens == 2
        assert message.usage.total_tokens == 22
        assert message.usage.cost_usd is None

    asyncio.run(scenario())


def test_reported_usage_is_never_replaced_by_an_estimate(monkeypatch: Any) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        message = await client.complete(
            [UserMessage(content=[TextContent(text="a" * 700)])]
        )

        assert message.usage.estimated is False
        assert message.usage.total_tokens == 10

    asyncio.run(scenario())


def test_reasoning_effort_drops_temperature(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(
        LLMConfig(
            model="fake/o3",
            providers=PROVIDERS,
            models=MODELS,
            temperature=0.7,
            extra={"reasoning_effort": "high"},
            max_retries=0,
        )
    )

    async def scenario() -> None:
        await client.complete([UserMessage(content=[TextContent(text="hi")])])

    asyncio.run(scenario())

    assert captured["reasoning_effort"] == "high"
    assert captured["temperature"] is None


def test_switching_model_switches_its_key_and_base_url(monkeypatch: Any) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(
        LLMConfig(
            model="deepseek/deepseek-chat",
            providers={
                "deepseek": ProviderConfig(
                    name="deepseek",
                    api_key="deepseek-key",
                    base_url="https://api.deepseek.com/v1",
                ),
                "openai": ProviderConfig(name="openai", api_key="openai-key"),
            },
            models=MODELS,
            max_retries=0,
        )
    )

    async def scenario() -> None:
        await client.complete([UserMessage(content=[TextContent(text="hi")])])
        await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], model="openai/gpt-4o-mini"
        )

    asyncio.run(scenario())

    assert [request["model"] for request in sent] == [
        "deepseek/deepseek-chat",
        "openai/gpt-4o-mini",
    ]
    assert [request["api_key"] for request in sent] == ["deepseek-key", "openai-key"]
    assert [request["base_url"] for request in sent] == [
        "https://api.deepseek.com/v1",
        None,
    ]


def test_an_unroutable_model_is_refused_before_the_request(monkeypatch: Any) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise AssertionError("the request must not be sent")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], model="openai/gpt-4o-mini"
        )

    with pytest.raises(ConfigError, match="openai"):
        asyncio.run(scenario())


def test_an_unknown_model_is_refused_before_the_request(monkeypatch: Any) -> None:
    async def fake_acompletion(**kwargs: Any) -> Any:
        raise AssertionError("the request must not be sent")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], model="fake/unknown"
        )

    with pytest.raises(ConfigError, match="not in the models file"):
        asyncio.run(scenario())


def test_a_thinking_level_overrides_the_global_reasoning_effort(
    monkeypatch: Any,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = LLMClient(fake_config(temperature=0.7, extra={"reasoning_effort": "low"}))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], thinking_level="max"
        )

    asyncio.run(scenario())

    assert captured["reasoning_effort"] == "max"
    assert captured["temperature"] is None


def test_thinking_level_off_sends_no_reasoning_parameters(
    monkeypatch: Any,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    client = LLMClient(fake_config(temperature=0.7, extra={"reasoning_effort": "high"}))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="hi")])], thinking_level="off"
        )

    asyncio.run(scenario())

    assert "reasoning_effort" not in captured
    assert captured["temperature"] == 0.7


def test_a_text_only_model_gets_a_placeholder_for_the_users_image(
    monkeypatch: Any,
) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")
    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="look"), image])],
            model="fake/o3",
        )

    asyncio.run(scenario())

    assert captured["messages"][0]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "text", "text": "(image omitted: model does not support images)"},
    ]


def test_an_image_model_gets_the_users_image(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    async def fake_acompletion(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")
    client = LLMClient(fake_config(max_retries=0))

    async def scenario() -> None:
        await client.complete(
            [UserMessage(content=[TextContent(text="look"), image])],
        )

    asyncio.run(scenario())

    assert captured["messages"][0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,aGVsbG8="},
    }
