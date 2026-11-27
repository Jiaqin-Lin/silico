from __future__ import annotations

from app.core.agent_loop import TransformContext
from app.core.messages import Message, SystemMessage, is_aborted
from app.core.tool_execution import complete_tool_rounds


def build_transform_context(system_prompt: str) -> TransformContext:
    """Build the default context transform: prompt first, then whole tool rounds."""

    async def transform(messages: list[Message]) -> list[Message]:
        kept = [
            message
            for message in messages
            if not isinstance(message, SystemMessage) and not is_aborted(message)
        ]
        return [SystemMessage(content=system_prompt), *complete_tool_rounds(kept)]

    return transform


def context_messages(messages: list[Message]) -> list[Message]:
    """The part of a stored transcript that belongs in the model context."""
    return complete_tool_rounds(
        [
            message
            for message in messages
            if not isinstance(message, SystemMessage) and not is_aborted(message)
        ]
    )


__all__ = ["build_transform_context", "context_messages"]
