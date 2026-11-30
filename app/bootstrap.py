from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.agent import AgentCatalog, SessionRegistry
from app.core.llm import StreamFn
from app.core.tools import (
    ToolRegistry,
    bash_tool,
    edit_tool,
    read_tool,
    write_tool,
)
from app.llm import LLMClient, LLMConfig
from app.resources import resources_root
from app.settings import Settings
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

    async def close(self) -> None:
        """Close every open session file and the registry that owns them."""
        await self.registry.close()


async def build_runtime(
    *,
    sessions_dir: str | Path | None = None,
    llm: StreamFn | None = None,
    tools: ToolRegistry | None = None,
    agents: AgentCatalog | None = None,
) -> Runtime:
    """Assemble the local runtime; nothing outside this process is required."""
    settings = Settings.from_env()
    catalog = agents or AgentCatalog.from_directory(resources_root() / "agents")

    selected_tools = tools or ToolRegistry()
    for builtin in (read_tool, write_tool, edit_tool, bash_tool):
        if builtin.name not in selected_tools.names():
            selected_tools.register(builtin)
    if llm is None:
        llm_config = LLMConfig.from_settings(settings)
        selected_llm: StreamFn = LLMClient(llm_config)
        models = llm_config
    else:
        selected_llm = llm
        models = None

    store = FileSessionStore(
        Path(sessions_dir) if sessions_dir is not None else settings.sessions_path()
    )
    registry = SessionRegistry(
        store=store,
        agents=catalog,
        stream_fn=selected_llm,
        tools=selected_tools,
        models=models,
        skills_root=resources_root() / "skills",
    )
    return Runtime(store=store, registry=registry, agents=catalog)
