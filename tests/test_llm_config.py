"""A model is routed to its own provider's credentials, or it is refused.

The bug this file locks down: one global `API_KEY` was sent with every model,
so an agent YAML could switch providers and still sign requests with the old
key. Now the only credential a request can carry is the key the user saved in
Settings.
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
    base_url: https://api.deepseek.com/v1
  openai: {}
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


def test_each_provider_uses_only_its_own_saved_key(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)

    providers = load_providers(path, keys={"deepseek": "ds-key", "openai": "oa-key"})

    assert providers["deepseek"].api_key == "ds-key"
    assert providers["openai"].api_key == "oa-key"
    assert providers["deepseek"].base_url == "https://api.deepseek.com/v1"
    assert providers["openai"].base_url is None


def test_a_model_picks_the_entry_its_prefix_names(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, keys={"deepseek": "ds-key"}),
    )

    assert config.provider_for("deepseek/deepseek-reasoner").api_key == "ds-key"


def test_provider_prefixes_are_matched_case_insensitively() -> None:
    assert provider_name("DeepSeek/deepseek-chat") == "deepseek"


def test_an_unlisted_provider_is_an_error_not_a_fallback(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, keys={"deepseek": "ds-key"}),
    )

    with pytest.raises(ConfigError, match="deepseek.*openai") as raised:
        config.provider_for("mistral/mistral-large")

    assert "known: deepseek, openai" in str(raised.value)


def test_a_model_without_a_provider_prefix_is_rejected(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(model="deepseek-chat", providers=load_providers(path))

    with pytest.raises(ConfigError, match="no provider prefix"):
        config.provider_for("deepseek-chat")


def test_a_provider_without_a_saved_key_points_at_settings(tmp_path: Path) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        providers=load_providers(path, keys={"deepseek": "ds-key"}),
    )

    with pytest.raises(ConfigError, match="openai.*no saved API key"):
        config.provider_for("openai/gpt-4o-mini")


def test_a_provider_that_requires_no_key_sends_none(tmp_path: Path) -> None:
    path = write_providers(
        tmp_path,
        """
providers:
  local:
    requires_key: false
    base_url: http://127.0.0.1:11434/v1
""",
    )
    config = LLMConfig(model="local/qwen", providers=load_providers(path))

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
        load_providers(path)


def test_a_providers_file_still_naming_a_variable_is_rejected(
    tmp_path: Path,
) -> None:
    path = write_providers(
        tmp_path,
        """
providers:
  openai:
    api_key_env: OPENAI_API_KEY
""",
    )

    with pytest.raises(ValidationError, match="api_key_env"):
        load_providers(path)


def test_a_missing_providers_file_says_where_to_look(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="providers file not found"):
        load_providers(tmp_path / "absent.yaml")


def test_building_the_config_defers_a_missing_key_until_a_model_needs_it(
    tmp_path: Path,
) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)
    settings = Settings(
        model="openai/gpt-4o-mini",
        providers_file=str(path),
        models_file=str(models),
    )

    config = LLMConfig.from_settings(settings)

    assert config.model_options()[1].available is False
    with pytest.raises(ConfigError, match="no saved API key"):
        config.provider_for("openai/gpt-4o-mini")


def test_building_the_config_resolves_the_default_models_key(
    tmp_path: Path,
) -> None:
    path = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)
    settings = Settings(
        model="deepseek/deepseek-chat",
        providers_file=str(path),
        models_file=str(models),
    )

    config = LLMConfig.from_settings(settings, keys={"deepseek": "ds-key"})

    assert config.provider_for("deepseek/deepseek-chat").api_key == "ds-key"


def test_the_default_tables_ship_next_to_the_package() -> None:
    providers = load_providers(DEFAULT_PROVIDERS_FILE)

    assert DEFAULT_PROVIDERS_FILE.parent == REPO_ROOT
    assert {"deepseek", "openai", "anthropic"} <= set(providers)
    assert all(entry.requires_key for entry in providers.values())
    assert all(entry.api_key is None for entry in providers.values())


def test_settings_without_paths_load_the_shipped_tables() -> None:
    config = LLMConfig.from_settings(
        Settings(model="deepseek/deepseek-flash"), keys={"deepseek": "ds-key"}
    )

    assert config.provider_for("deepseek/deepseek-flash").api_key == "ds-key"
    assert config.model_info("openai/gpt-4o-mini").accepts_images is True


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
    assert models[model_key("deepseek/deepseek-v4-pro")].accepts_images is False
    providers = load_providers(REPO_ROOT / "providers.yaml")
    assert {provider_name(name) for name in models} <= set(providers)


def test_model_keys_normalize_only_the_provider_prefix() -> None:
    assert model_key("DeepSeek/deepseek-chat") == "deepseek/deepseek-chat"


def test_building_the_config_refuses_a_default_model_outside_the_catalog(
    tmp_path: Path,
) -> None:
    providers = write_providers(
        tmp_path,
        """
providers:
  deepseek: {}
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

    with pytest.raises(ConfigError, match="not in the models file"):
        LLMConfig.from_settings(
            Settings(
                model="deepseek/deepseek-chat",
                providers_file=str(providers),
                models_file=str(models),
            )
        )


def test_model_options_expose_every_allowed_model_in_name_order(
    tmp_path: Path,
) -> None:
    path = write_models(tmp_path, TWO_MODELS)
    config = LLMConfig(
        model="deepseek/deepseek-chat",
        models=load_models(path),
    )

    options = config.model_options()

    assert [option.model for option in options] == [
        "deepseek/deepseek-chat",
        "openai/gpt-4o-mini",
    ]
    assert options[0].info.accepts_images is False
    assert options[1].info.accepts_images is True


def test_a_saved_key_makes_its_models_available_and_masks_the_key(
    tmp_path: Path,
) -> None:
    providers = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)

    config = LLMConfig.from_settings(
        Settings(providers_file=str(providers), models_file=str(models)),
        keys={"openai": "sk-user-openai"},
    )

    options = {option.model: option for option in config.model_options()}
    assert options["openai/gpt-4o-mini"].available is True
    assert options["deepseek/deepseek-chat"].available is False
    provider = config.provider_options()
    openai = next(option for option in provider if option.name == "openai")
    assert openai.configured is True
    assert openai.key_hint == "••••enai"
    assert "sk-user-openai" not in repr(provider)
    assert "sk-user-openai" not in repr(config.providers["openai"])


def test_without_model_env_the_default_prefers_a_provider_with_a_key(
    tmp_path: Path,
) -> None:
    providers = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)

    config = LLMConfig.from_settings(
        Settings(providers_file=str(providers), models_file=str(models)),
        keys={"openai": "sk-user-openai"},
    )

    assert config.model == "openai/gpt-4o-mini"


def test_an_environment_variable_never_becomes_a_key(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-environment")
    providers = write_providers(tmp_path, TWO_PROVIDERS)
    models = write_models(tmp_path, TWO_MODELS)

    config = LLMConfig.from_settings(
        Settings(
            model="deepseek/deepseek-chat",
            providers_file=str(providers),
            models_file=str(models),
        )
    )

    with pytest.raises(ConfigError, match="no saved API key"):
        config.provider_for("deepseek/deepseek-chat")
    source = next(
        option for option in config.provider_options() if option.name == "deepseek"
    )
    assert source.configured is False
