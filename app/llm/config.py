from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.llm import ModelInfo, ModelOption, ProviderOption
from app.settings import Settings

from .key_store import mask_key

# Deployment tables live next to the package, so launching the app from
# another working directory still loads the files this build ships with.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROVIDERS_FILE = _PROJECT_ROOT / "providers.yaml"
DEFAULT_MODELS_FILE = _PROJECT_ROOT / "models.yaml"

_PROVIDER_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")


class ConfigError(RuntimeError):
    """The deployment's model or provider table cannot serve a request."""


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """One provider's endpoint and key, as named by a model's prefix.

    The key comes from the user's saved settings and nowhere else, so a
    provider with `requires_key` and no saved key cannot serve a request.
    """

    name: str
    api_key: str | None = field(default=None, repr=False)
    requires_key: bool = True
    base_url: str | None = None


@dataclass(slots=True)
class LLMConfig:
    """Request defaults plus the tables that route and describe each model.

    The tables are replaced in place when a user saves a key, so a live session
    and its client see the new provider without rebuilding the runtime.
    """

    model: str
    providers: dict[str, ProviderConfig] = field(default_factory=dict)
    models: dict[str, ModelInfo] = field(default_factory=dict)
    temperature: float | None = None
    timeout_s: float | None = 120.0
    max_retries: int = 3
    extra: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        keys: Mapping[str, str] | None = None,
    ) -> LLMConfig:
        """Build the tables; a missing key is deferred until a model needs it."""
        providers = load_providers(
            settings.providers_file or DEFAULT_PROVIDERS_FILE, keys=keys
        )
        models = load_models(settings.models_file or DEFAULT_MODELS_FILE)
        if not models:
            raise ConfigError("the models file has no models")
        config = cls(
            model=settings.model or _default_model(models, providers),
            providers=providers,
            models=models,
        )
        config.model_info(config.model)
        for name in models:
            prefix = provider_name(name)
            if prefix not in providers:
                raise ConfigError(
                    f"model {name!r} in the models file asks for provider {prefix!r}, "
                    "which is not in the providers file"
                )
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
        if entry.requires_key and entry.api_key is None:
            raise ConfigError(
                f"provider {name!r} has no saved API key; open Settings to add "
                "one, or set `requires_key: false` in the providers file if it "
                "needs none"
            )
        return entry

    def model_info(self, model: str) -> ModelInfo:
        """What `model` can read; a model the models file omits is an error."""
        key = model_key(model)
        info = self.models.get(key)
        if info is None:
            known = ", ".join(sorted(self.models)) or "none"
            raise ConfigError(
                f"model {model!r} is not in the models file (known: {known})"
            )
        return info

    def model_options(self) -> list[ModelOption]:
        """Every model this deployment allows, in name order."""
        providers = {option.name: option for option in self.provider_options()}
        return [
            ModelOption(
                model=name,
                info=info,
                available=(
                    providers[provider_name(name)].configured
                    if provider_name(name) in providers
                    else False
                ),
            )
            for name, info in sorted(self.models.items())
        ]

    def provider_options(self) -> list[ProviderOption]:
        """The providers a settings page can ask for a key, in name order."""
        return [
            ProviderOption(
                name=entry.name,
                base_url=entry.base_url,
                requires_key=entry.requires_key,
                configured=entry.api_key is not None or not entry.requires_key,
                key_hint=mask_key(entry.api_key),
            )
            for _, entry in sorted(self.providers.items())
        ]


def model_key(model: str) -> str:
    """The catalog key for a model name: lower-case provider, exact model id."""
    name = provider_name(model)
    return f"{name}/{model.partition('/')[2].strip()}"


def provider_name(model: str) -> str:
    """The litellm prefix of a model name, which is what selects the provider."""
    name, separator, rest = model.partition("/")
    if not separator or not name.strip() or not rest.strip():
        raise ConfigError(
            f"model {model!r} has no provider prefix; write it as '<provider>/<model>'"
        )
    return name.strip().lower()


def load_providers(
    path: Path | str,
    *,
    keys: Mapping[str, str] | None = None,
) -> dict[str, ProviderConfig]:
    """Read the providers file and attach the keys the user saved."""
    source = Path(path)
    if not source.is_file():
        raise ConfigError(
            f"providers file not found: {source}; the repo ships one at "
            f"{DEFAULT_PROVIDERS_FILE}"
        )
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    parsed = _ProvidersFile.model_validate(data if data is not None else {})
    saved = keys or {}
    result: dict[str, ProviderConfig] = {}
    for name, entry in parsed.providers.items():
        api_key = saved.get(name) or None
        result[name] = ProviderConfig(
            name=name,
            api_key=api_key,
            requires_key=entry.requires_key,
            base_url=entry.base_url,
        )
    return result


def _default_model(
    models: Mapping[str, ModelInfo], providers: Mapping[str, ProviderConfig]
) -> str:
    """First model whose provider is ready, else the first catalog entry."""
    ready = [
        name
        for name in sorted(models)
        if (entry := providers.get(provider_name(name))) is not None
        and (entry.api_key is not None or not entry.requires_key)
    ]
    return (ready or sorted(models))[0]


def load_models(
    path: Path | str,
) -> dict[str, ModelInfo]:
    """Read the model table; every listed model must name its input modalities."""
    source = Path(path)
    if not source.is_file():
        raise ConfigError(
            f"models file not found: {source}; the repo ships one at "
            f"{DEFAULT_MODELS_FILE}"
        )
    data = yaml.safe_load(source.read_text(encoding="utf-8"))
    parsed = _ModelsFile.model_validate(data if data is not None else {})
    return {
        model_key(name): ModelInfo(input=tuple(entry.input))
        for name, entry in parsed.models.items()
    }


class _ProviderEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requires_key: bool = True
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


class _ModelsFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    models: dict[str, _ModelEntry] = Field(default_factory=dict)

    @field_validator("models")
    @classmethod
    def _model_names_are_routable(
        cls, value: dict[str, _ModelEntry]
    ) -> dict[str, _ModelEntry]:
        normalized: dict[str, _ModelEntry] = {}
        for name, entry in value.items():
            try:
                key = model_key(name)
            except ConfigError as exc:
                raise ValueError(str(exc)) from exc
            if key in normalized:
                raise ValueError(f"model {key!r} is listed twice")
            normalized[key] = entry
        return normalized


class _ModelEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    input: list[Literal["text", "image"]] = Field(min_length=1)


__all__ = [
    "DEFAULT_MODELS_FILE",
    "DEFAULT_PROVIDERS_FILE",
    "ConfigError",
    "LLMConfig",
    "ProviderConfig",
    "load_models",
    "load_providers",
    "model_key",
    "provider_name",
]
