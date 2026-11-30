"""Turn arbitrary image bytes into one inline image a provider accepts.

The policy is copied from pi: detect the format from the bytes, keep PNG, JPEG,
GIF and WebP, convert anything else to PNG, and fit the result inside 2000x2000
and 4.5MB of base64. Resizing tries PNG and JPEG in pi's preference order.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from PIL import Image, ImageOps, UnidentifiedImageError

from .messages import ImageContent

MAX_IMAGE_WIDTH = 2000
MAX_IMAGE_HEIGHT = 2000
MAX_IMAGE_BASE64_BYTES = int(4.5 * 1024 * 1024)
JPEG_QUALITIES = (80, 85, 70, 55, 40)

_SUPPORTED = {"image/png", "image/jpeg", "image/gif", "image/webp"}
_IMAGE_ERRORS = (
    UnidentifiedImageError,
    Image.DecompressionBombError,
    OSError,
    ValueError,
)

CONVERSION_FAILED = (
    "[Image omitted: could not be converted to a supported inline image format.]"
)
RESIZE_FAILED = (
    "[Image omitted: could not be resized below the inline image size limit.]"
)


@dataclass(frozen=True, slots=True)
class ImageOk:
    """An image the provider can accept, plus notes for the model."""

    image: ImageContent
    hints: tuple[str, ...] = ()
    type: Literal["ok"] = "ok"


@dataclass(frozen=True, slots=True)
class ImageFailed:
    """Why the bytes could not become an inline image."""

    message: str
    type: Literal["failed"] = "failed"


ImageResult = ImageOk | ImageFailed


def detect_image_mime(data: bytes) -> str | None:
    """The image type of `data` from its content, or None when it is not an image."""
    try:
        with Image.open(BytesIO(data)) as image:
            media_type = Image.MIME.get(image.format or "")
            if media_type:
                return media_type
            if image.format:
                return f"image/{image.format.lower()}"
    except _IMAGE_ERRORS:
        return None
    return None


def process_image(data: bytes, mime_type: str | None = None) -> ImageResult:
    """Normalize and, when needed, shrink one image; never raises for bad bytes."""
    try:
        with Image.open(BytesIO(data)) as opened:
            opened.load()
            image = ImageOps.exif_transpose(opened)
            if image is not opened:
                image.load()
            source_mime = detect_image_mime(data) or mime_type or "image/png"
            original = (image.width, image.height)
    except _IMAGE_ERRORS:
        return ImageFailed(CONVERSION_FAILED)

    converted_from = None if source_mime in _SUPPORTED else source_mime
    try:
        payload = _as_png(image) if converted_from else _encode(data)
        media_type = "image/png" if converted_from else source_mime
        if _within_limits(original) and len(payload) < MAX_IMAGE_BASE64_BYTES:
            hints = (
                (f"[Image converted from {converted_from} to {media_type}.]",)
                if converted_from
                else ()
            )
            return ImageOk(
                image=ImageContent(data=payload, mime_type=media_type),
                hints=hints,
            )
        encoded = _resize(image, original)
    except _IMAGE_ERRORS:
        return ImageFailed(CONVERSION_FAILED)

    if encoded is None:
        return ImageFailed(RESIZE_FAILED)

    payload, media_type, size = encoded
    hints: list[str] = []
    if converted_from:
        hints.append(f"[Image converted from {converted_from} to {media_type}.]")
    if size != original:
        scale = original[0] / size[0]
        hints.append(
            f"[Image: original {original[0]}x{original[1]}, displayed at "
            f"{size[0]}x{size[1]}. Multiply coordinates by {scale:.2f} to map "
            "to original image.]"
        )
    return ImageOk(
        image=ImageContent(data=payload, mime_type=media_type),
        hints=tuple(hints),
    )


def _within_limits(size: tuple[int, int]) -> bool:
    """Whether an image this size can be sent without resizing."""
    width, height = size
    return width <= MAX_IMAGE_WIDTH and height <= MAX_IMAGE_HEIGHT


def _resize(
    image: Image.Image, original: tuple[int, int]
) -> tuple[str, str, tuple[int, int]] | None:
    """The first preferred PNG/JPEG encoding that fits, or None if none does."""
    width, height = _bounded(original)
    while True:
        resized = image.resize((width, height), Image.Resampling.LANCZOS)
        for payload, media_type in _candidates(resized):
            if len(payload) < MAX_IMAGE_BASE64_BYTES:
                return payload, media_type, (width, height)
        if (width, height) == (1, 1):
            return None
        width = max(1, int(width * 0.75))
        height = max(1, int(height * 0.75))


def _bounded(size: tuple[int, int]) -> tuple[int, int]:
    width, height = size
    if width > MAX_IMAGE_WIDTH:
        height = round(height * MAX_IMAGE_WIDTH / width)
        width = MAX_IMAGE_WIDTH
    if height > MAX_IMAGE_HEIGHT:
        width = round(width * MAX_IMAGE_HEIGHT / height)
        height = MAX_IMAGE_HEIGHT
    return max(1, width), max(1, height)


def _candidates(image: Image.Image) -> list[tuple[str, str]]:
    """Encodings in pi's preference order: smaller of PNG/JPEG 80, then lower."""
    png = (_as_png(image), "image/png")
    jpegs = [(_as_jpeg(image, quality), "image/jpeg") for quality in JPEG_QUALITIES]
    first, second = (
        (jpegs[0], png) if len(jpegs[0][0]) < len(png[0]) else (png, jpegs[0])
    )
    return [first, second, *jpegs[1:]]


def _as_jpeg(image: Image.Image, quality: int) -> str:
    rgb = image.convert("RGB") if image.mode not in ("RGB", "L") else image
    buffer = BytesIO()
    rgb.save(buffer, format="JPEG", quality=quality)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _as_png(image: Image.Image) -> str:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


__all__ = [
    "CONVERSION_FAILED",
    "ImageFailed",
    "ImageOk",
    "ImageResult",
    "MAX_IMAGE_BASE64_BYTES",
    "MAX_IMAGE_HEIGHT",
    "MAX_IMAGE_WIDTH",
    "RESIZE_FAILED",
    "detect_image_mime",
    "process_image",
]
