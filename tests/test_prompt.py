from __future__ import annotations

import asyncio
import base64
from io import BytesIO

from PIL import Image

from app.agent.prompt import INVALID_BASE64, prepare_attachments, user_content
from app.core.messages import ImageContent, TextContent


def png_base64(size: tuple[int, int] = (8, 8)) -> str:
    buffer = BytesIO()
    Image.new("RGB", size, "red").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def test_text_without_images_is_returned_unchanged() -> None:
    text, images = asyncio.run(prepare_attachments("hello", None))

    assert text == "hello"
    assert images == ()


def test_a_valid_image_is_normalized_and_kept() -> None:
    image = ImageContent(data=png_base64(), mime_type="image/png")

    text, images = asyncio.run(prepare_attachments("look", [image]))

    assert text == "look"
    assert len(images) == 1
    assert images[0].mime_type == "image/png"


def test_a_bad_base64_payload_becomes_a_hint() -> None:
    image = ImageContent(data="not base64!!", mime_type="image/png")

    text, images = asyncio.run(prepare_attachments("look", [image]))

    assert images == ()
    assert text == f"look\n\n{INVALID_BASE64}"


def test_a_resized_image_appends_its_dimension_hint() -> None:
    image = ImageContent(data=png_base64((3000, 100)), mime_type="image/png")

    text, images = asyncio.run(prepare_attachments("look", [image]))

    assert len(images) == 1
    assert "Multiply coordinates by 1.50" in text


def test_user_content_is_a_string_without_images_and_blocks_with_them() -> None:
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    assert user_content("hello", ()) == [TextContent(text="hello")]
    assert user_content("look", (image,)) == [
        TextContent(text="look"),
        image,
    ]
    assert user_content("", (image,)) == [image]


def test_wrapped_base64_is_still_accepted() -> None:
    payload = png_base64()
    wrapped = "\n".join(
        payload[index : index + 16] for index in range(0, len(payload), 16)
    )
    image = ImageContent(data=wrapped, mime_type="image/png")

    text, images = asyncio.run(prepare_attachments("look", [image]))

    assert text == "look"
    assert len(images) == 1
