"""Turn the path a model wrote into the path the filesystem sees."""

from __future__ import annotations

from pathlib import Path


def resolve_path(raw: str, cwd: Path | None = None) -> Path:
    """Resolve a tool path against `cwd`, accepting a leading `@` and `~`."""
    text = raw.strip()
    if text.startswith("@"):
        text = text[1:]
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = (cwd or Path.cwd()) / path
    return path.resolve()


__all__ = ["resolve_path"]
