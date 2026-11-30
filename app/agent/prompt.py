"""Normalize caller-supplied images before they become a user message."""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections.abc import Sequence

from app.core.images import ImageFailed, process_image
from app.core.messages import Content, ImageContent, TextContent

INVALID_BASE64 = "[Image omitted: invalid base64 image data.]"


async def prepare_attachments(
    text: str, images: Sequence[ImageContent] | None
) -> tuple[str, tuple[ImageContent, ...]]:
    """Normalize images off the event loop and append their hints to `text`."""
    if not images:
        return text, ()
    return await asyncio.to_thread(_prepare, text, list(images))


def user_content(text: str, images: Sequence[ImageContent]) -> Content:
    """A user message's content: text alone, or text followed by its images."""
    if not images:
        return text
    blocks = [TextContent(text=text)] if text else []
    blocks.extend(images)
    return blocks


def _prepare(
    text: str, images: Sequence[ImageContent]
) -> tuple[str, tuple[ImageContent, ...]]:
    normalized: list[ImageContent] = []
    hints: list[str] = []
    for image in images:
        try:
            data = base64.b64decode("".join(image.data.split()), validate=True)
        except (binascii.Error, ValueError):
            hints.append(INVALID_BASE64)
            continue
        result = process_image(data, image.mime_type)
        match result:
            case ImageFailed(message=message):
                hints.append(message)
            case _:
                normalized.append(result.image)
                hints.extend(result.hints)

    if hints:
        note = "\n".join(hints)
        text = f"{text}\n\n{note}" if text else note
    return text, tuple(normalized)


__all__ = ["INVALID_BASE64", "prepare_attachments", "user_content"]
