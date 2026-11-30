"""What the model sees: the system prompt, the skill catalog, and whole rounds.

Stored messages are not sent verbatim. The prompt is rebuilt from the config
and the loaded skills, aborted answers are left out, and a tool round is only
sent when every call in it has a result.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.core.agent_loop import TransformContext
from app.core.messages import (
    BranchSummaryMessage,
    Content,
    Message,
    SystemMessage,
    TextContent,
    UserMessage,
    content_text,
    is_aborted,
)
from app.core.tool_execution import complete_tool_rounds

from .skills import Skill, format_skills_for_prompt

BRANCH_SUMMARY_PREFIX = (
    "The following is a summary of a branch that this conversation came back "
    "from:\n\n<summary>\n"
)
BRANCH_SUMMARY_SUFFIX = "</summary>"


def visible_skills(skills: Sequence[Skill]) -> list[Skill]:
    """The skills the model may decide to load itself."""
    return [skill for skill in skills if not skill.disable_model_invocation]


def compose_system_prompt(base: str, skills: Sequence[Skill]) -> str:
    """The configured prompt plus the catalog of skills the model may invoke."""
    return base + format_skills_for_prompt(visible_skills(skills))


def with_system_prompt(
    system_prompt: str, messages: Sequence[Message]
) -> list[Message]:
    """The request as the model reads it: the current prompt, then the messages."""
    return [SystemMessage(content=system_prompt), *messages]


def transform_context(system_prompt: str) -> TransformContext:
    """Build the default context transform: prompt first, then whole tool rounds."""

    async def transform(messages: list[Message]) -> list[Message]:
        return with_system_prompt(system_prompt, context_messages(messages))

    return transform


def render_branch_summary(summary: str) -> str:
    """The branch summary as the model reads it; the wording is pi's."""
    return f"{BRANCH_SUMMARY_PREFIX}{summary}{BRANCH_SUMMARY_SUFFIX}"


async def convert_to_llm(messages: list[Message]) -> list[Message]:
    """Render our own message kinds as provider messages the model can read."""
    return [
        UserMessage(
            content=[TextContent(text=render_branch_summary(message.summary))],
            timestamp=message.timestamp,
        )
        if isinstance(message, BranchSummaryMessage)
        else message
        for message in messages
    ]


def context_messages(messages: list[Message]) -> list[Message]:
    """The part of a stored transcript that belongs in the model context."""
    return merge_user_turns(
        complete_tool_rounds(
            [
                message
                for message in messages
                if not isinstance(message, SystemMessage) and not is_aborted(message)
            ]
        )
    )


def merge_user_turns(messages: Sequence[Message]) -> list[Message]:
    """Turn a run of user messages into one, as Anthropic requires.

    Two questions in a row happen when an answer is aborted or its tool round
    was dropped. The model still needs to read both questions. The merged
    message keeps the first question's timestamp: that is when the run began.
    """
    merged: list[Message] = []
    for message in messages:
        if (
            isinstance(message, UserMessage)
            and merged
            and isinstance(merged[-1], UserMessage)
        ):
            previous = merged[-1]
            merged[-1] = UserMessage(
                content=_merged_content(previous.content, message.content),
                timestamp=previous.timestamp,
            )
            continue
        merged.append(message)
    return merged


def _merged_content(left: Content, right: Content) -> Content:
    """Join two user turns without dropping either turn's images."""
    if _is_text_only(left) and _is_text_only(right):
        return [TextContent(text=f"{content_text(left)}\n\n{content_text(right)}")]
    return [*left, TextContent(text="\n\n"), *right]


def _is_text_only(content: Content) -> bool:
    return all(isinstance(block, TextContent) for block in content)


__all__ = [
    "BRANCH_SUMMARY_PREFIX",
    "BRANCH_SUMMARY_SUFFIX",
    "compose_system_prompt",
    "context_messages",
    "convert_to_llm",
    "merge_user_turns",
    "render_branch_summary",
    "transform_context",
    "visible_skills",
    "with_system_prompt",
]
