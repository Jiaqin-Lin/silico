"""Settings are read once, and required values fail where they are used."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.agent.config import load_agent_config
from app.settings import Settings


def test_from_env_reads_every_value(monkeypatch: Any) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://db/example")
    monkeypatch.setenv("MODEL", "openai/test-model")
    monkeypatch.setenv("API_KEY", "secret")
    monkeypatch.setenv("BASE_URL", "https://example.test/v1")
    monkeypatch.setenv("SKILLS_DIR", "./skills")

    settings = Settings.from_env()

    assert settings.database_url == "postgresql://db/example"
    assert settings.model == "openai/test-model"
    assert settings.api_key == "secret"
    assert settings.base_url == "https://example.test/v1"
    assert settings.skills_dir == "./skills"


def test_blank_values_are_treated_as_unset(monkeypatch: Any) -> None:
    monkeypatch.setenv("MODEL", "")

    settings = Settings.from_env()

    assert settings.model is None


def test_required_values_raise_a_readable_error() -> None:
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        Settings().require_database_url()
    with pytest.raises(RuntimeError, match="MODEL"):
        Settings().require_model()


def test_a_config_is_read_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text(
        "name: tester\n"
        "system_prompt: You are a test agent.\n"
        "model: openai/test-model\n"
        "tools: [read, bash]\n"
        "skills: [writing/SKILL.md]\n"
        "max_steps: 3\n",
        encoding="utf-8",
    )

    config = load_agent_config(path)

    assert config.name == "tester"
    assert config.model == "openai/test-model"
    assert config.tools == ["read", "bash"]
    assert config.skills == ["writing/SKILL.md"]
    assert config.max_steps == 3
    assert config.context_window is None
    assert config.reserve_tokens == 16384


def test_an_unknown_key_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text(
        "name: tester\nsystem_prompt: prompt\nmax_step: 3\n", encoding="utf-8"
    )

    with pytest.raises(ValidationError, match="max_step"):
        load_agent_config(path)


def test_a_config_file_must_be_a_mapping(tmp_path: Path) -> None:
    path = tmp_path / "tester.yaml"
    path.write_text("- name: tester\n", encoding="utf-8")

    with pytest.raises(TypeError, match="YAML mapping"):
        load_agent_config(path)


def test_the_example_agent_file_in_the_repo_loads() -> None:
    path = Path(__file__).resolve().parents[1] / "agents" / "example.yaml"

    config = load_agent_config(path)

    assert config.name == "example"
    assert config.tools == ["read", "bash"]
