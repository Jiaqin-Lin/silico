"""User API keys are local, masked in the interface, and never in the repo."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from app.llm.key_store import (
    MAX_KEY_LENGTH,
    ProviderKeyError,
    ProviderKeyStore,
    mask_key,
)


def test_a_missing_key_file_reads_as_no_keys(tmp_path: Path) -> None:
    store = ProviderKeyStore(tmp_path / "provider-keys.json")

    assert store.read() == {}


def test_saved_keys_survive_a_new_store_object(tmp_path: Path) -> None:
    path = tmp_path / "provider-keys.json"
    ProviderKeyStore(path).write({"openai": "sk-openai", "deepseek": "sk-deepseek"})

    assert ProviderKeyStore(path).read() == {
        "deepseek": "sk-deepseek",
        "openai": "sk-openai",
    }


def test_the_key_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "provider-keys.json"
    ProviderKeyStore(path).set_key("openai", "sk-openai")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_setting_an_empty_key_removes_it(tmp_path: Path) -> None:
    store = ProviderKeyStore(tmp_path / "provider-keys.json")
    store.set_key("openai", "sk-openai")
    store.set_key("deepseek", "sk-deepseek")

    store.set_key("openai", "")

    assert store.read() == {"deepseek": "sk-deepseek"}


def test_a_malformed_key_file_is_an_error_not_an_empty_mapping(
    tmp_path: Path,
) -> None:
    path = tmp_path / "provider-keys.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(ProviderKeyError, match="无法读取"):
        ProviderKeyStore(path).read()


def test_a_wrong_key_file_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "provider-keys.json"
    path.write_text(
        json.dumps({"version": 99, "providers": {"openai": "sk-openai"}}),
        encoding="utf-8",
    )

    with pytest.raises(ProviderKeyError, match="版本"):
        ProviderKeyStore(path).read()


def test_keys_with_whitespace_are_refused(tmp_path: Path) -> None:
    store = ProviderKeyStore(tmp_path / "provider-keys.json")

    with pytest.raises(ProviderKeyError, match="空白"):
        store.set_key("openai", "sk two parts")


def test_an_overlong_key_is_refused_before_it_reaches_the_file(tmp_path: Path) -> None:
    store = ProviderKeyStore(tmp_path / "provider-keys.json")

    with pytest.raises(ProviderKeyError, match="太长"):
        store.set_key("openai", "x" * (MAX_KEY_LENGTH + 1))

    assert store.read() == {}


def test_masking_keeps_only_a_short_suffix() -> None:
    assert mask_key("sk-1234567890") == "••••7890"
    assert mask_key("short") == "••••"
    assert mask_key(None) is None
