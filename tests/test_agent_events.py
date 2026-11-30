"""The in-memory event union: one shape per lifecycle point, no store types."""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from app.core.events import (
    AgentEnd,
    AgentEvent,
    MessageEnd,
    MessageStart,
    ToolExecutionEnd,
    TurnEnd,
    TurnStart,
)
from app.core.messages import (
    AssistantMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)

ADAPTER = TypeAdapter(AgentEvent)


def test_the_stream_is_a_tagged_union() -> None:
    event = ADAPTER.validate_python({"type": "turn_start"})
    assert isinstance(event, TurnStart)

    ended = ADAPTER.validate_python(
        {
            "type": "turn_end",
            "message": AssistantMessage(content=[TextContent(text="done")]).model_dump(
                mode="json"
            ),
            "tool_results": [],
        }
    )
    assert isinstance(ended, TurnEnd)
    assert ended.message.text == "done"


def test_an_unknown_tag_is_rejected_at_the_boundary() -> None:
    with pytest.raises(ValidationError):
        ADAPTER.validate_python({"type": "run_finished"})


def test_a_tool_result_round_trips_through_the_union() -> None:
    message = ToolResultMessage(
        tool_call_id="c1",
        tool_name="echo",
        content=[TextContent(text="hi")],
        details={"lines": 1},
    )
    event = ADAPTER.validate_python(
        MessageStart(message=message).model_dump(mode="json")
    )
    assert isinstance(event, MessageStart)
    assert event.message == message


def test_message_and_agent_events_carry_their_payload() -> None:
    assistant = AssistantMessage(content=[TextContent(text="hi")])
    assert MessageEnd(message=assistant).message is assistant
    assert AgentEnd(messages=[assistant]).messages == [assistant]
    assert UserMessage(content=[TextContent(text="q")]).role == "user"


def test_tool_execution_end_keeps_details_and_error_flag() -> None:
    event = ToolExecutionEnd(
        tool_call_id="c1",
        tool_name="bash",
        content="boom",
        details={"exit": 1},
        is_error=True,
        duration_ms=12.5,
    )
    assert event.is_error is True
    assert event.details == {"exit": 1}
    assert event.duration_ms == 12.5
