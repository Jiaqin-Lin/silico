from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from app.agent import AgentCatalog, SessionRegistry
from app.core.llm import ModelOption, ProviderOption, StreamFn
from app.core.tools import (
    ToolRegistry,
    bash_tool,
    edit_tool,
    read_tool,
    write_tool,
)
from app.llm import LLMClient, LLMConfig
from app.llm.key_store import DEFAULT_KEY_PATH, ProviderKeyError, ProviderKeyStore
from app.resources import resources_root
from app.settings import DEFAULT_SESSIONS_DIR, Settings
from app.store.session import SessionReader
from app.store.session_file import FileSessionStore

__all__ = ["Runtime", "build_runtime"]


@dataclass(slots=True)
class Runtime:
    """The local runtime: session files plus the objects that serve them.

    `store` is the read-only view a caller gets; writes go through `registry`,
    which owns the run lock and the one session object per file.
    """

    store: SessionReader
    registry: SessionRegistry
    agents: AgentCatalog
    model_options: tuple[ModelOption, ...] = ()
    provider_options: tuple[ProviderOption, ...] = ()
    key_store_error: str | None = None
    key_store: ProviderKeyStore | None = None
    llm_config: LLMConfig | None = field(default=None, repr=False)
    settings: Settings | None = None

    def model_available(self, model: str) -> bool:
        """Whether a saved key can serve `model` right now."""
        if not self.model_options:
            return True
        matched = [option for option in self.model_options if option.model == model]
        # An injected stream may name a model outside the picker's catalog.
        return all(option.available for option in matched) if matched else True

    def set_provider_key(self, provider: str, key: str) -> None:
        """Persist one provider key and refresh the live model catalog in place."""
        if self.key_store is None or self.llm_config is None:
            raise ValueError("这个运行时不支持在界面上配置 API Key")
        name = provider.strip().lower()
        if name not in self.llm_config.providers:
            known = ", ".join(sorted(self.llm_config.providers)) or "none"
            raise ValueError(f"未知 Provider {provider!r}（可用：{known}）")
        if self.key_store_error is not None:
            # The old file is unreadable; overwrite it instead of failing every
            # attempt to recover from the settings page.
            self.key_store.write({name: key} if key.strip() else {})
        else:
            self.key_store.set_key(name, key)
        self.key_store_error = None
        self._reload_keys()

    def _reload_keys(self) -> None:
        if self.key_store is None or self.llm_config is None:
            return
        settings = self.settings or Settings()
        keys = self.key_store.read()
        fresh = LLMConfig.from_settings(settings, keys=keys)
        current = self.llm_config.model
        self.llm_config.providers = fresh.providers
        self.llm_config.models = fresh.models
        options = fresh.model_options()
        available = [option.model for option in options if option.available]
        if not any(option.model == current and option.available for option in options):
            self.llm_config.model = available[0] if available else fresh.model
        self.model_options = tuple(options)
        self.provider_options = tuple(fresh.provider_options())

    async def close(self) -> None:
        """Close every open session file and the registry that owns them."""
        await self.registry.close()


async def build_runtime(
    *,
    sessions_dir: str | Path | None = None,
    llm: StreamFn | None = None,
    tools: ToolRegistry | None = None,
    agents: AgentCatalog | None = None,
    key_store: ProviderKeyStore | None = None,
    settings: Settings | None = None,
) -> Runtime:
    """Assemble the local runtime; nothing outside this process is required."""
    settings = settings or Settings()
    catalog = agents or AgentCatalog.from_directory(resources_root() / "agents")

    selected_tools = tools or ToolRegistry()
    for builtin in (read_tool, write_tool, edit_tool, bash_tool):
        if builtin.name not in selected_tools.names():
            selected_tools.register(builtin)
    model_options: tuple[ModelOption, ...] = ()
    provider_options: tuple[ProviderOption, ...] = ()
    key_store_error: str | None = None
    stored_keys: ProviderKeyStore | None = None
    llm_config: LLMConfig | None = None
    if llm is None:
        stored_keys = key_store or ProviderKeyStore(DEFAULT_KEY_PATH)
        keys: dict[str, str] = {}
        try:
            keys = stored_keys.read()
        except ProviderKeyError as exc:
            # A corrupt file must not lock the settings page out of fixing it.
            key_store_error = str(exc)
        llm_config = LLMConfig.from_settings(settings, keys=keys)
        selected_llm: StreamFn = LLMClient(llm_config)
        models = llm_config
        model_options = tuple(llm_config.model_options())
        provider_options = tuple(llm_config.provider_options())
    else:
        selected_llm = llm
        models = None

    store = FileSessionStore(
        Path(sessions_dir) if sessions_dir is not None else DEFAULT_SESSIONS_DIR
    )
    registry = SessionRegistry(
        store=store,
        agents=catalog,
        stream_fn=selected_llm,
        tools=selected_tools,
        models=models,
        skills_root=resources_root() / "skills",
    )
    return Runtime(
        store=store,
        registry=registry,
        agents=catalog,
        model_options=model_options,
        provider_options=provider_options,
        key_store_error=key_store_error,
        key_store=stored_keys,
        llm_config=llm_config,
        settings=settings,
    )
