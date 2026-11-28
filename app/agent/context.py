"""What the model sees: the system prompt, the skill catalog, and whole rounds.

Stored messages are not sent verbatim. The prompt is rebuilt from the config
and the loaded skills, aborted answers are left out, and a tool round is only
sent when every call in it has a result.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.core.agent_loop import TransformContext
from app.core.messages import Message, SystemMessage, is_aborted
from app.core.tool_execution import complete_tool_rounds

from .skills import Skill, format_skills_for_prompt


def visible_skills(skills: Sequence[Skill]) -> list[Skill]:
    """The skills the model may decide to load itself."""
    return [skill for skill in skills if not skill.disable_model_invocation]


def compose_system_prompt(base: str, skills: Sequence[Skill]) -> str:
    """The configured prompt plus the catalog of skills the model may invoke."""
    return base + format_skills_for_prompt(visible_skills(skills))


def transform_context(system_prompt: str) -> TransformContext:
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


__all__ = [
    "compose_system_prompt",
    "context_messages",
    "transform_context",
    "visible_skills",
]
