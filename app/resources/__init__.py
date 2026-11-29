"""The agents and skills that ship with this version of the app."""

from pathlib import Path


def resources_root() -> Path:
    """The directory holding the built-in agents and skills."""
    return Path(__file__).resolve().parent


__all__ = ["resources_root"]
