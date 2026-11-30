"""The turn loop and its hooks: which hook runs when, and what it may replace.

Nothing here builds a session or a store. The loop is driven directly, so a
failure points at the loop rather than at the composition around it.
"""

from __future__ import annotations

import asyncio
from typing import Any

from app.core.agent_loop import (
    AgentContext,
    AgentLoopConfig,
    TurnContext,
    TurnDecision,
    TurnUpdate,
    run_agent_loop,
)
from app.core.events import AgentEvent, MessageEnd
from app.core.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    UserMessage,
    content_text,
)
from app.core.tool_execution import complete_tool_rounds
from tests.fakes import FakeLLM, assistant, make_tools, request_options


class Recorder:
    """One log of hook calls, so the order is asserted, not just the effect."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def note(self, name: str) -> None:
        self.calls.append(name)


async def drive(
    llm: FakeLLM,
    *,
    prompts: list[Message] | None = None,
    tools: list | None = None,  # type: ignore[type-arg]
    config: dict[str, Any] | None = None,
) -> tuple[list[Message], list[AgentEvent]]:
    events: list[AgentEvent] = []

    async def emit(event: AgentEvent) -> None:
        events.append(event)

    options = {
        "get_request_options": request_options(llm.model),
        **(config or {}),
    }
    produced = await run_agent_loop(
        list(prompts or [UserMessage(content=[TextContent(text="go")])]),
        list(tools or []),
        AgentLoopConfig(stream_fn=llm, **options),
        emit,
    )
    return produced, events


def test_the_hooks_run_in_the_documented_order() -> None:
    async def scenario() -> None:
        log = Recorder()
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )

        async def transform(messages: list[Message]) -> list[Message]:
            log.note("transform_context")
            return messages

        async def convert(messages: list[Message]) -> list[Message]:
            log.note("convert_to_llm")
            return messages

        async def prepare_request() -> AgentContext | None:
            log.note("prepare_request")
            return None

        async def prepare_next_turn(  # noqa: ARG001
            turn: TurnContext,
        ) -> TurnUpdate | None:
            log.note("prepare_next_turn")
            return None

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            log.note("finish_turn")
            return None

        async def steering() -> list[Message]:
            log.note("get_steering_messages")
            return []

        async def follow_up() -> list[Message]:
            log.note("get_follow_up_messages")
            return []

        await drive(
            llm,
            tools=make_tools([]),
            config={
                "transform_context": transform,
                "convert_to_llm": convert,
                "prepare_request": prepare_request,
                "prepare_next_turn": prepare_next_turn,
                "finish_turn": finish_turn,
                "get_steering_messages": steering,
                "get_follow_up_messages": follow_up,
            },
        )

        # Steering is polled before the first turn (a message may have arrived
        # while the run was being set up) and after every finished turn.
        assert log.calls == [
            "get_steering_messages",
            "prepare_request",
            "transform_context",
            "convert_to_llm",
            "finish_turn",
            "get_steering_messages",
            "prepare_next_turn",
            "get_steering_messages",
            "prepare_request",
            "transform_context",
            "convert_to_llm",
            "finish_turn",
            "get_steering_messages",
            "get_follow_up_messages",
        ]

    asyncio.run(scenario())


def test_prepare_request_runs_after_the_prompt_is_appended() -> None:
    async def scenario() -> None:
        order: list[str] = []

        async def prepare_request() -> AgentContext | None:
            order.append("prepare_request")
            return None

        async def emit(event: AgentEvent) -> None:
            if isinstance(event, MessageEnd):
                order.append(f"message_end:{event.message.role}")

        await run_agent_loop(
            [UserMessage(content=[TextContent(text="go")])],
            [],
            AgentLoopConfig(
                stream_fn=FakeLLM([assistant(TextContent(text="ok"))]),
                get_request_options=request_options("fake-model"),
                prepare_request=prepare_request,
            ),
            emit,
        )

        assert order == [
            "message_end:user",
            "prepare_request",
            "message_end:assistant",
        ]

    asyncio.run(scenario())


def test_transform_context_runs_before_conversion_on_every_request() -> None:
    async def scenario() -> None:
        order: list[str] = []
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )

        async def transform(messages: list[Message]) -> list[Message]:
            order.append("transform")
            return [UserMessage(content=[TextContent(text="replaced")]), *messages[1:]]

        async def convert(messages: list[Message]) -> list[Message]:
            order.append("convert")
            return messages

        await drive(
            llm,
            tools=make_tools([]),
            config={"transform_context": transform, "convert_to_llm": convert},
        )

        assert order == ["transform", "convert", "transform", "convert"]
        assert content_text(llm.requests[0]["messages"][0].content) == "replaced"
        assert content_text(llm.requests[1]["messages"][0].content) == "replaced"

    asyncio.run(scenario())


def test_a_half_written_tool_round_in_the_prepared_context_is_dropped() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(TextContent(text="ok"))])

        async def prepare_request() -> AgentContext:
            return AgentContext(
                messages=[
                    UserMessage(content=[TextContent(text="go")]),
                    assistant(
                        ToolCallContent(id="c9", name="echo", arguments={"text": "x"}),
                        stop_reason="tool_use",
                    ),
                    UserMessage(content=[TextContent(text="again")]),
                ]
            )

        await drive(
            llm,
            config={
                "convert_to_llm": _whole_rounds,
                "prepare_request": prepare_request,
            },
        )

        sent = llm.requests[0]["messages"]
        assert [message.role for message in sent] == ["user", "user"]

    asyncio.run(scenario())


def test_prepare_next_turn_can_replace_the_context_and_add_messages() -> None:
    async def scenario() -> None:
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )

        async def prepare_next_turn(turn: TurnContext) -> TurnUpdate | None:
            if not turn.tool_results:
                return None
            return TurnUpdate(
                context=AgentContext(
                    messages=[
                        UserMessage(content=[TextContent(text="rewritten start")])
                    ],
                    tools=turn.context.tools,
                ),
                messages=[UserMessage(content=[TextContent(text="extra note")])],
            )

        produced, _ = await drive(
            llm,
            tools=make_tools([]),
            config={"prepare_next_turn": prepare_next_turn},
        )

        roles = [message.role for message in llm.requests[1]["messages"]]
        assert roles == ["user", "user"]
        assert content_text(llm.requests[1]["messages"][0].content) == "rewritten start"
        assert content_text(llm.requests[1]["messages"][1].content) == "extra note"
        # The injected message is announced and returned like any other.
        assert [message.role for message in produced] == [
            "user",
            "assistant",
            "toolResult",
            "user",
            "assistant",
        ]

    asyncio.run(scenario())


def test_follow_up_is_asked_for_only_when_no_tool_or_steering_keeps_the_loop() -> None:
    async def scenario() -> None:
        asked: list[bool] = []
        queue = ["one more"]

        async def follow_up() -> list[Message]:
            asked.append(True)
            return (
                [UserMessage(content=[TextContent(text=queue.pop(0))])] if queue else []
            )

        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="stopped")),
                assistant(TextContent(text="continued")),
            ]
        )

        produced, _ = await drive(
            llm,
            tools=make_tools([]),
            config={"get_follow_up_messages": follow_up},
        )

        # Never asked between the tool turn and its answer: the tool already
        # keeps the loop going. Asked once after the plain answer.
        assert asked == [True, True]
        assert [message.role for message in produced] == [
            "user",
            "assistant",
            "toolResult",
            "assistant",
            "user",
            "assistant",
        ]
        assert produced[-1].text == "continued"

    asyncio.run(scenario())


def test_finish_turn_can_continue_after_a_plain_answer() -> None:
    async def scenario() -> None:
        calls = 0

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            nonlocal calls
            calls += 1
            return TurnDecision("continue") if calls == 1 else TurnDecision("end")

        llm = FakeLLM(
            [
                assistant(TextContent(text="first")),
                assistant(TextContent(text="second")),
            ]
        )
        produced, _ = await drive(llm, config={"finish_turn": finish_turn})

        assert len(llm.requests) == 2
        assert [message.role for message in produced] == [
            "user",
            "assistant",
            "assistant",
        ]

    asyncio.run(scenario())


def test_a_length_cut_with_tool_calls_fails_the_calls_and_continues() -> None:
    async def scenario() -> None:
        llm = FakeLLM(
            [
                assistant(
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    ToolCallContent(id="c2", name="echo", arguments={"text": "b"}),
                    stop_reason="length",
                ),
                assistant(TextContent(text="retried")),
            ]
        )
        produced, events = await drive(llm, tools=make_tools([]))

        results = [message for message in produced if message.role == "toolResult"]
        assert [result.tool_call_id for result in results] == ["c1", "c2"]
        assert all(result.is_error for result in results)
        assert [event.type for event in events].count("tool_execution_end") == 2

    asyncio.run(scenario())


def test_an_error_turn_can_be_retried_when_finish_turn_continues() -> None:
    async def scenario() -> None:
        llm = FakeLLM(
            [
                assistant(stop_reason="error", error_message="prompt is too long"),
                assistant(TextContent(text="after compaction")),
            ]
        )

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            if turn.message.stop_reason != "error":
                return None
            return TurnDecision(
                "continue",
                context=AgentContext(
                    messages=[UserMessage(content=[TextContent(text="compacted")])],
                    tools=turn.context.tools,
                ),
            )

        produced, events = await drive(llm, config={"finish_turn": finish_turn})

        assert [message.role for message in llm.requests[1]["messages"]] == ["user"]
        assert produced[-1].text == "after compaction"
        # The failed turn still ends before the retry turn starts.
        assert [event.type for event in events].count("turn_end") == 2

    asyncio.run(scenario())


def test_an_aborted_turn_is_not_retried() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(stop_reason="aborted")])

        async def finish_turn(turn: TurnContext) -> TurnDecision | None:
            return TurnDecision("continue")

        produced, events = await drive(llm, config={"finish_turn": finish_turn})

        assert len(llm.requests) == 1
        assert [message.role for message in produced] == ["user", "assistant"]
        assert events[-1].type == "agent_end"

    asyncio.run(scenario())


def test_the_loop_stops_when_nothing_asks_for_more() -> None:
    async def scenario() -> None:
        llm = FakeLLM([assistant(TextContent(text="done"))])
        produced, events = await drive(llm)

        assert [event.type for event in events] == [
            "agent_start",
            "message_start",
            "message_end",
            "turn_start",
            "message_start",
            "message_end",
            "turn_end",
            "agent_end",
        ]
        assert produced[-1].role == "assistant"
        assert events[-1].messages == produced

    asyncio.run(scenario())


def test_the_message_list_grows_in_turn_order() -> None:
    async def scenario() -> None:
        llm = FakeLLM(
            [
                assistant(
                    TextContent(text="checking"),
                    ToolCallContent(id="c1", name="echo", arguments={"text": "a"}),
                    stop_reason="tool_use",
                ),
                assistant(TextContent(text="done")),
            ]
        )
        produced, _ = await drive(llm, tools=make_tools([]))

        assert [message.role for message in produced] == [
            "user",
            "assistant",
            "toolResult",
            "assistant",
        ]
        assert isinstance(produced[1], AssistantMessage)
        assert produced[1].tool_calls[0].id == "c1"

    asyncio.run(scenario())


async def _whole_rounds(messages: list[Message]) -> list[Message]:
    return complete_tool_rounds(messages)
