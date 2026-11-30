"""Settings are read once, and required values fail where they are used."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.agent.config import load_agent_config
from app.settings import Settings


def test_from_env_reads_every_value(monkeypatch: Any) -> None:
    monkeypatch.setenv("MODEL", "openai/test-model")
    monkeypatch.setenv("PROVIDERS_FILE", "config/providers.yaml")
    monkeypatch.setenv("MODELS_FILE", "config/models.yaml")
    monkeypatch.setenv("SESSIONS_DIR", "./sessions")

    settings = Settings.from_env()

    assert settings.model == "openai/test-model"
    assert settings.providers_file == "config/providers.yaml"
    assert settings.models_file == "config/models.yaml"
    assert settings.sessions_dir == "./sessions"
    assert settings.sessions_path() == Path("./sessions")


def test_blank_values_are_treated_as_unset(monkeypatch: Any) -> None:
    monkeypatch.setenv("MODEL", "")
    monkeypatch.delenv("SESSIONS_DIR", raising=False)

    settings = Settings.from_env()

    assert settings.model is None


def test_the_default_session_directory_lives_under_home(monkeypatch: Any) -> None:
    monkeypatch.delenv("SESSIONS_DIR", raising=False)
    monkeypatch.setenv("HOME", "/home/tester")

    settings = Settings.from_env()

    assert settings.sessions_path() == Path("/home/tester/.reuben-agent/sessions")


def test_required_values_raise_a_readable_error() -> None:
    with pytest.raises(RuntimeError, match="MODEL"):
        Settings().require_model()


def test_a_config_is_read_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text(
        "id: tester\n"
        "name: Tester\n"
        "description: A test agent.\n"
        "system_prompt: You are a test agent.\n"
        "tools: [read, bash]\n"
        "skills: [writing/SKILL.md]\n"
        "max_steps: 3\n",
        encoding="utf-8",
    )

    config = load_agent_config(path)

    assert config.id == "tester"
    assert config.name == "Tester"
    assert config.description == "A test agent."
    assert config.hidden is False
    assert config.tools == ["read", "bash"]
    assert config.skills == ["writing/SKILL.md"]
    assert config.max_steps == 3
    assert config.context_window is None
    assert config.reserve_tokens == 16384


def test_an_unknown_key_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text(
        "id: tester\nname: Tester\nsystem_prompt: prompt\nmax_step: 3\n",
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match="max_step"):
        load_agent_config(path)


@pytest.mark.parametrize("key", ["model", "thinking_level"])
def test_a_config_cannot_pin_the_model_or_the_thinking_level(
    tmp_path: Path, key: str
) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text(
        f"id: tester\nname: Tester\nsystem_prompt: prompt\n{key}: value\n",
        encoding="utf-8",
    )

    with pytest.raises(ValidationError, match=key):
        load_agent_config(path)


def test_a_config_file_must_be_a_mapping(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text("- name: tester\n", encoding="utf-8")

    with pytest.raises(TypeError, match="YAML mapping"):
        load_agent_config(path)


def test_the_example_agent_file_in_the_package_loads() -> None:
    path = Path(__file__).resolve().parents[1] / "app" / "resources" / "agents"
    path = path / "example.yaml"

    config = load_agent_config(path)

    assert config.id == "example"
    assert config.name == "example"
    assert config.tools == ["read", "bash"]
