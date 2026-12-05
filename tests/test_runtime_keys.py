"""API keys entered at runtime make models available without a restart."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.agent import AgentCatalog
from app.bootstrap import build_runtime
from app.llm.key_store import ProviderKeyStore
from app.settings import Settings
from app.ui.service import UiService
from tests.fakes import make_config, make_registry

PROVIDERS = """
providers:
  deepseek: {}
  openai: {}
"""

MODELS = """
models:
  deepseek/deepseek-chat:
    input: [text]
  openai/gpt-4o-mini:
    input: [text, image]
"""


async def _runtime(tmp_path: Path):
    providers = tmp_path / "providers.yaml"
    providers.write_text(PROVIDERS, encoding="utf-8")
    models = tmp_path / "models.yaml"
    models.write_text(MODELS, encoding="utf-8")
    settings = Settings(
        model="deepseek/deepseek-chat",
        providers_file=str(providers),
        models_file=str(models),
    )
    key_store = ProviderKeyStore(tmp_path / "provider-keys.json")
    return await build_runtime(
        sessions_dir=tmp_path / "sessions",
        agents=AgentCatalog([make_config()]),
        tools=make_registry([]),
        key_store=key_store,
        settings=settings,
    )


def test_a_runtime_starts_without_model_or_keys(tmp_path: Path) -> None:
    async def scenario() -> None:
        providers = tmp_path / "providers.yaml"
        providers.write_text(PROVIDERS, encoding="utf-8")
        models = tmp_path / "models.yaml"
        models.write_text(MODELS, encoding="utf-8")
        settings = Settings(
            providers_file=str(providers),
            models_file=str(models),
        )
        runtime = await build_runtime(
            sessions_dir=tmp_path / "sessions",
            agents=AgentCatalog([make_config()]),
            tools=make_registry([]),
            key_store=ProviderKeyStore(tmp_path / "provider-keys.json"),
            settings=settings,
        )
        try:
            assert runtime.llm_config is not None
            assert runtime.llm_config.model == "deepseek/deepseek-chat"
            assert all(not option.configured for option in runtime.provider_options)
            assert all(not option.available for option in runtime.model_options)
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_runtime_saves_a_key_and_refreshes_model_availability(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        try:
            assert runtime.model_available("deepseek/deepseek-chat") is False

            runtime.set_provider_key("deepseek", "sk-deepseek")

            assert runtime.model_available("deepseek/deepseek-chat") is True
            assert runtime.key_store is not None
            assert runtime.key_store.read()["deepseek"] == "sk-deepseek"
            option = next(
                item for item in runtime.provider_options if item.name == "deepseek"
            )
            assert option.configured is True
            assert option.key_hint == "••••seek"
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_a_saved_key_is_still_there_after_the_runtime_restarts(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        first = await _runtime(tmp_path)
        try:
            first.set_provider_key("openai", "sk-openai")
        finally:
            await first.close()

        second = await _runtime(tmp_path)
        try:
            assert second.model_available("openai/gpt-4o-mini") is True
            option = next(
                item for item in second.provider_options if item.name == "openai"
            )
            assert option.key_hint == "••••enai"
        finally:
            await second.close()

    asyncio.run(scenario())


def test_saving_a_key_switches_the_default_away_from_an_unusable_model(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        try:
            assert runtime.llm_config is not None
            assert runtime.llm_config.model == "deepseek/deepseek-chat"

            runtime.set_provider_key("openai", "sk-openai")

            assert runtime.llm_config.model == "openai/gpt-4o-mini"
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_the_service_saves_a_key_without_opening_a_session(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        service = UiService(runtime)
        try:
            result = await service.save_api_key("openai", "sk-openai")

            assert result["state"] is None
            assert result["bootstrap"]["key_store_error"] is None
            openai = next(
                item
                for item in result["bootstrap"]["providers"]
                if item["name"] == "openai"
            )
            assert openai["configured"] is True
            models = {
                item["model"]: item["available"]
                for item in result["bootstrap"]["models"]
            }
            assert models["openai/gpt-4o-mini"] is True
            assert models["deepseek/deepseek-chat"] is False
            assert "sk-openai" not in str(result)
        finally:
            await service.close()

    asyncio.run(scenario())


def test_saving_a_key_switches_an_open_session_off_an_unusable_model(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        service = UiService(runtime)
        try:
            snapshot = await service.create_session("test", str(tmp_path))
            assert snapshot["model"] == "deepseek/deepseek-chat"

            result = await service.save_api_key("openai", "sk-openai")

            assert result["state"]["model"] == "openai/gpt-4o-mini"
        finally:
            await service.close()

    asyncio.run(scenario())


def test_clearing_a_saved_key_leaves_the_provider_unconfigured(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        try:
            runtime.set_provider_key("deepseek", "sk-saved")

            runtime.set_provider_key("deepseek", "")

            option = next(
                item for item in runtime.provider_options if item.name == "deepseek"
            )
            assert option.configured is False
            assert option.key_hint is None
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_a_corrupt_key_file_does_not_prevent_the_settings_page_from_opening(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        path = tmp_path / "provider-keys.json"
        path.write_text("{broken", encoding="utf-8")
        runtime = await _runtime(tmp_path)
        try:
            assert runtime.key_store_error is not None

            runtime.set_provider_key("openai", "sk-openai")

            assert runtime.key_store_error is None
            assert runtime.model_available("openai/gpt-4o-mini") is True
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_unknown_provider_is_refused_and_existing_keys_stay(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime = await _runtime(tmp_path)
        try:
            runtime.set_provider_key("openai", "sk-openai")
            with pytest.raises(ValueError, match="未知 Provider"):
                runtime.set_provider_key("mistral", "sk-mistral")

            assert runtime.key_store is not None
            assert runtime.key_store.read() == {"openai": "sk-openai"}
        finally:
            await runtime.close()

    asyncio.run(scenario())
