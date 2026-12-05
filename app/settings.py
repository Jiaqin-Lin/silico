"""Deployment parameters, passed explicitly by whoever builds the runtime.

Nothing here is read from the environment: the provider and model tables are
files that ship with the code, and the session directory is fixed for this
build. Tests and scripts pass a `Settings` value or a `sessions_dir` argument
instead of exporting variables, so a running app cannot be reconfigured behind
the desktop's back.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

DEFAULT_SESSIONS_DIR = Path.home() / ".silico" / "sessions"


@dataclass(frozen=True, slots=True)
class Settings:
    """Which tables to load and which model a non-desktop caller starts with.

    `model` is only a default: the desktop picks from the picker and the keys
    the user saved, so it never sets this field.
    """

    model: str | None = None
    providers_file: str | None = None
    models_file: str | None = None


__all__ = ["DEFAULT_SESSIONS_DIR", "Settings"]
