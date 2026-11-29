from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.settings import Settings

DEFAULT_PROVIDERS_FILE = Path("providers.yaml")

_PROVIDER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


class ConfigError(RuntimeError):
    """A model cannot be routed to credentials; the deployment has to change."""


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """One provider's endpoint and key, as named by a model's prefix."""

    name: str
    api_key: str | None = None
    api_key_env: str | None = None
    base_url: str | None = None


@dataclass(frozen=True, slots=True)
class LLMConfig:
    """Request defaults plus the table that maps a model to its own credentials."""

    model: str
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    temperature: float | None = None
    timeout_s: float | None = 120.0
    max_retries: int = 3
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings: Settings) -> LLMConfig:
        """Build the config and refuse to start if the default model has no key."""
        providers = load_providers(settings.providers_file or DEFAULT_PROVIDERS_FILE)
        config = cls(model=settings.require_model(), providers=providers)
        config.provider_for(config.model)
        return config

    def provider_for(self, model: str) -> ProviderConfig:
        """Credentials for `model`; never falls back to another provider's key."""
        name = provider_name(model)
        entry = self.providers.get(name)
        if entry is None:
            known = ", ".join(sorted(self.providers)) or "none"
            raise ConfigError(
                f"model {model!r} asks for provider {name!r}, "
                f"which is not in the providers file (known: {known})"
            )
        if entry.api_key_env is not None and entry.api_key is None:
            raise ConfigError(
                f"provider {name!r} declares {entry.api_key_env}, "
                "but that variable is empty or unset"
            )
        return entry


def provider_name(model: str) -> str:
    """The litellm prefix of a model name, which is what selects the provider."""
    name, separator, rest = model.partition("/")
    if not separator or not name.strip() or not rest.strip():
        raise ConfigError(
            f"model {model!r} has no provider prefix; write it as '<provider>/<model>'"
        )
    return name.strip().lower()


def load_providers(
    path: Path | str, env: Mapping[str, str] | None = None
) -> dict[str, ProviderConfig]:
    """Read the providers file and resolve each declared key from the environment."""
    source = Path(path)
    if not source.is_file():
        raise ConfigError(
            f"providers file not found: {source}; the repo ships one at "
            f"{DEFAULT_PROVIDERS_FILE}, or point PROVIDERS_FILE at another copy"
        )
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    parsed = _ProvidersFile.model_validate(data if data is not None else {})
    values = os.environ if env is None else env
    return {
        name: ProviderConfig(
            name=name,
            api_key=_lookup(values, entry.api_key_env),
            api_key_env=entry.api_key_env,
            base_url=entry.base_url,
        )
        for name, entry in parsed.providers.items()
    }


def _lookup(env: Mapping[str, str], variable: str | None) -> str | None:
    if variable is None:
        return None
    return env.get(variable) or None


class _ProviderEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    api_key_env: str | None = Field(default=None, min_length=1)
    base_url: str | None = Field(default=None, min_length=1)


class _ProvidersFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    providers: dict[str, _ProviderEntry] = Field(default_factory=dict)

    @field_validator("providers")
    @classmethod
    def _names_are_prefixes(
        cls, value: dict[str, _ProviderEntry]
    ) -> dict[str, _ProviderEntry]:
        normalized: dict[str, _ProviderEntry] = {}
        for name, entry in value.items():
            key = name.strip().lower()
            if not _PROVIDER_NAME.fullmatch(key):
                raise ValueError(
                    f"provider name must match {_PROVIDER_NAME.pattern}: {name!r}"
                )
            if key in normalized:
                raise ValueError(f"provider {key!r} is listed twice")
            normalized[key] = entry
        return normalized


__all__ = [
    "DEFAULT_PROVIDERS_FILE",
    "ConfigError",
    "LLMConfig",
    "ProviderConfig",
    "load_providers",
    "provider_name",
]
