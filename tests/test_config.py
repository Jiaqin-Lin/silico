"""Settings are read once, and required values fail where they are used."""

from __future__ import annotations

from typing import Any

import pytest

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
