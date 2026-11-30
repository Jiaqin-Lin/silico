"""A model is routed to its own provider's credentials, or it is refused.

The bug this file locks down: one global `API_KEY` was sent with every model,
so an agent YAML could switch providers and still sign requests with the old
key. Now the providers file is the only source of keys.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.llm.config import (
    DEFAULT_PROVIDERS_FILE,
    ConfigError,
    LLMConfig,
    load_models,
    load_providers,
    model_key,
    provider_name,
)
from app.settings import Settings

TWO_PROVIDERS = """
providers:
  deepseek:
    api_key_env: DEEPSEEK_API_KEY
    base_url: https://api.deepseek.com/v1
  openai:
    api_key_env: OPENAI_API_KEY
"""

TWO_MODELS = """
models:
  deepseek/deepseek-chat:
    input: [text]
  openai/gpt-4o-mini:
    input: [text, image]
"""

REPO_ROOT = Path(__file__).resolve().parents[1]


def write_providers(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "providers.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def write_models(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_each_provider_reads_its_own_variable(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)

    providers = load_providers(
        path, env={"DEEPSEEK_API_KEY": "ds-key", "OPENAI_API_KEY": "oa-key"}
    )

    assert providers["deepseek"].api_key == "ds-key"
    assert providers["openai"].api_key == "oa-key"
    assert providers["deepseek"].base_url == "https://api.deepseek.com/v1"
    assert providers["openai"].base_url is None


def test_a_model_picks_the_entry_its_prefix_names(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, env={"DEEPSEEK_API_KEY": "ds-key"}),
    )

    assert config.provider_for("deepseek/deepseek-reasoner").api_key == "ds-key"


def test_provider_prefixes_are_matched_case_insensitively() -> None:
    assert provider_name("DeepSeek/deepseek-chat") == "deepseek"


def test_an_unlisted_provider_is_an_error_not_a_fallback(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, env={"DEEPSEEK_API_KEY": "ds-key"}),
    )

    with pytest.raises(ConfigError, match="deepseek.*openai") as raised:
        config.provider_for("mistral/mistral-large")

    assert "known: deepseek, openai" in str(raised.value)


def test_a_model_without_a_provider_prefix_is_rejected(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(model="deepseek-chat", providers=load_providers(path, env={}))

    with pytest.raises(ConfigError, match="no provider prefix"):
        config.provider_for("deepseek-chat")


def test_a_declared_but_empty_key_names_the_variable(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, env={"DEEPSEEK_API_KEY": "ds-key"}),
    )

    with pytest.raises(ConfigError, match="declares OPENAI_API_KEY"):
        config.provider_for("openai/gpt-4o-mini")


def test_a_provider_without_api_key_env_sends_no_key(tmp_path: Path) -> None:
    path = write_providers(
        tmp_path,
        """
providers:
  local:
    base_url: http://127.0.0.1:11434/v1
""",
    )
    config = LLMConfig(model="local/qwen", providers=load_providers(path, env={}))

    entry = config.provider_for("local/qwen")

    assert entry.api_key is None
    assert entry.base_url == "http://127.0.0.1:11434/v1"


def test_a_key_written_in_the_providers_file_is_rejected(tmp_path: Path) -> None:
    path = write_providers(
        tmp_path,
        """
providers:
  openai:
    api_key: sk-live-in-a-committed-file
""",
    )

    with pytest.raises(ValidationError, match="api_key"):
        load_providers(path, env={})


def test_a_missing_providers_file_says_where_to_look(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="providers file not found"):
        load_providers(tmp_path / "absent.yaml", env={})


def test_building_the_config_checks_the_default_model(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings = Settings(
        model="openai/gpt-4o-mini",
        providers_file=str(path),
        models_file=str(models),
    )

    with pytest.raises(ConfigError, match="OPENAI_API_KEY"):
        LLMConfig.from_settings(settings)


def test_building_the_config_resolves_the_default_models_key(
    tmp_path: Path, monkeypatch: Any
) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("MODEL", "deepseek/deepseek-chat")
    monkeypatch.setenv("PROVIDERS_FILE", str(path))
    monkeypatch.setenv("MODELS_FILE", str(models))

    config = LLMConfig.from_settings(Settings.from_env())

    assert config.provider_for("deepseek/deepseek-chat").api_key == "ds-key"


def test_the_providers_file_in_the_repo_loads() -> None:
    providers = load_providers(REPO_ROOT / "providers.yaml", env={})

    assert {"deepseek", "openai", "anthropic"} <= set(providers)
    assert all(entry.api_key is None for entry in providers.values())
    assert (REPO_ROOT / DEFAULT_PROVIDERS_FILE).is_file()


def test_the_readme_quick_start_model_is_routable() -> None:
    providers = load_providers(REPO_ROOT / "providers.yaml", env={})
    models = load_models(REPO_ROOT / "models.yaml")

    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    default_model = next(
        line.split("=", 1)[1]
        for line in env_example.splitlines()
        if line.startswith("MODEL=")
    )

    assert provider_name(default_model) in providers
    assert model_key(default_model) in models


def test_the_example_env_file_never_carries_a_global_key() -> None:
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "\nAPI_KEY=" not in env_example


def test_building_the_config_falls_back_to_the_shipped_providers_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    (tmp_path / "providers.yaml").write_text(TWO_PROVIDERS, encoding="utf-8")
    (tmp_path / "models.yaml").write_text(TWO_MODELS, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")

    config = LLMConfig.from_settings(Settings(model="deepseek/deepseek-chat"))

    assert config.provider_for("deepseek/deepseek-chat").api_key == "ds-key"


def test_a_model_missing_from_the_models_file_is_refused() -> None:
    config = LLMConfig(model="deepseek/deepseek-chat", providers={})

    with pytest.raises(ConfigError, match="not in the models file"):
        config.model_info("deepseek/deepseek-reasoner")


def test_a_catalog_model_must_have_a_provider(tmp_path: Path) -> None:
    path = write_providers(
        tmp_path,
        """
providers:
  deepseek:
    base_url: https://api.deepseek.com/v1
""",
    )
    models = write_models(tmp_path, TWO_MODELS)

    with pytest.raises(ConfigError, match="openai.*providers file"):
        LLMConfig.from_settings(
            Settings(
                model="deepseek/deepseek-chat",
                providers_file=str(path),
                models_file=str(models),
            )
        )


def test_a_model_must_declare_its_input_modalities(tmp_path: Path) -> None:
    path = write_models(
        tmp_path,
        """
models:
  deepseek/deepseek-chat: {}
""",
    )

    with pytest.raises(ValidationError, match="input"):
        load_models(path)


def test_the_models_file_in_the_repo_loads() -> None:
    models = load_models(REPO_ROOT / "models.yaml")

    assert models[model_key("deepseek/deepseek-flash")].accepts_images is True
    assert models[model_key("deepseek/deepseek-chat")].accepts_images is False
    providers = load_providers(REPO_ROOT / "providers.yaml", env={})
    assert {provider_name(name) for name in models} <= set(providers)


def test_model_keys_normalize_only_the_provider_prefix() -> None:
    assert model_key("DeepSeek/deepseek-chat") == "deepseek/deepseek-chat"


def test_building_the_config_refuses_a_default_model_outside_the_catalog(
    tmp_path: Path, monkeypatch: Any
) -> None:
    providers = write_providers(
        tmp_path,
        """
providers:
  deepseek:
    api_key_env: DEEPSEEK_API_KEY
""",
    )
    models = write_models(
        tmp_path,
        """
models:
  deepseek/deepseek-flash:
    input: [text, image]
""",
    )
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")

    with pytest.raises(ConfigError, match="not in the models file"):
        LLMConfig.from_settings(
            Settings(
                model="deepseek/deepseek-chat",
                providers_file=str(providers),
                models_file=str(models),
            )
        )
