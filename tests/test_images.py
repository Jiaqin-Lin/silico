from __future__ import annotations

import base64
from io import BytesIO

import pytest
from PIL import Image

import app.core.images as images
from app.core.images import (
    CONVERSION_FAILED,
    RESIZE_FAILED,
    detect_image_mime,
    process_image,
)


def encoded(size: tuple[int, int], image_format: str = "PNG") -> bytes:
    image = Image.new("RGB", size, "red")
    buffer = BytesIO()
    image.save(buffer, format=image_format)
    return buffer.getvalue()


def test_a_small_png_is_kept_as_written() -> None:
    data = encoded((32, 16))

    result = process_image(data)

    assert result.type == "ok"
    assert result.image.mime_type == "image/png"
    assert base64.b64decode(result.image.data) == data
    assert result.hints == ()


def test_a_bmp_is_converted_to_png_and_says_so() -> None:
    result = process_image(encoded((32, 16), "BMP"))

    assert result.type == "ok"
    assert result.image.mime_type == "image/png"
    assert result.hints == ("[Image converted from image/bmp to image/png.]",)
    assert Image.open(BytesIO(base64.b64decode(result.image.data))).format == "PNG"


def test_an_image_over_the_dimension_limit_is_resized() -> None:
    result = process_image(encoded((3000, 100)))

    assert result.type == "ok"
    resized = Image.open(BytesIO(base64.b64decode(result.image.data)))
    assert resized.size == (2000, 67)
    assert "Multiply coordinates by 1.50" in result.hints[0]


def test_non_image_bytes_report_the_conversion_failure() -> None:
    result = process_image(b"not an image")

    assert result.type == "failed"
    assert result.message == CONVERSION_FAILED


def test_an_image_that_cannot_be_small_enough_reports_the_size_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(images, "MAX_IMAGE_WIDTH", 4)
    monkeypatch.setattr(images, "MAX_IMAGE_HEIGHT", 4)
    monkeypatch.setattr(images, "MAX_IMAGE_BASE64_BYTES", 40)

    result = process_image(encoded((32, 32)))

    assert result.type == "failed"
    assert result.message == RESIZE_FAILED


def test_text_is_not_detected_as_an_image() -> None:
    assert detect_image_mime(b"hello\n") is None


def test_a_converted_image_that_is_too_large_is_resized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(images, "MAX_IMAGE_WIDTH", 100)
    monkeypatch.setattr(images, "MAX_IMAGE_HEIGHT", 100)
    monkeypatch.setattr(images, "MAX_IMAGE_BASE64_BYTES", 40)

    result = process_image(encoded((8, 8), "BMP"))

    assert result.type == "failed"
    assert result.message == RESIZE_FAILED
