"""The agents this build offers, loaded once from the files shipped with it.

The catalog is the only place that turns an agent id into a definition. A
session keeps the id its file records; opening it again resolves that id here
instead of asking the caller to pass a config.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .config import AgentConfig, load_agent_config


class UnknownAgent(LookupError):
    """The id is not in this build's agent catalog."""


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """What a picker shows for one agent."""

    id: str
    name: str
    description: str


class AgentCatalog:
    """The built-in agents, keyed by the permanent id in their YAML."""

    def __init__(self, agents: Sequence[AgentConfig]) -> None:
        by_id: dict[str, AgentConfig] = {}
        for agent in agents:
            if agent.id in by_id:
                raise ValueError(f"agent id {agent.id!r} is defined more than once")
            by_id[agent.id] = agent
        self._by_id = by_id

    @classmethod
    def from_directory(cls, path: Path) -> AgentCatalog:
        """Load every YAML in `path`; bad or duplicated definitions stop startup."""
        if not path.is_dir():
            raise ValueError(f"agent definitions are not a directory: {path}")
        files = sorted(
            file
            for file in path.iterdir()
            if file.suffix in {".yaml", ".yml"} and not file.name.startswith(".")
        )
        if not files:
            raise ValueError(f"no agent definitions in {path}")
        agents: list[AgentConfig] = []
        seen: dict[str, Path] = {}
        for file in files:
            try:
                agent = load_agent_config(file)
            except Exception as exc:
                raise ValueError(f"invalid agent definition {file}: {exc}") from exc
            if agent.id in seen:
                raise ValueError(
                    f"agent id {agent.id!r} is defined more than once: "
                    f"{seen[agent.id]} and {file}"
                )
            seen[agent.id] = file
            agents.append(agent)
        return cls(agents)

    def list(self) -> list[AgentSummary]:
        """Every offered agent, in id order; retired ones stay resolvable."""
        return [
            AgentSummary(
                id=agent.id,
                name=agent.name,
                description=agent.description,
            )
            for agent in sorted(self._by_id.values(), key=lambda agent: agent.id)
            if not agent.hidden
        ]

    def get(self, agent_id: str) -> AgentConfig:
        """The agent with this id, or an error naming the ones that exist."""
        agent = self._by_id.get(agent_id)
        if agent is None:
            known = ", ".join(sorted(self._by_id)) or "none"
            raise UnknownAgent(f"unknown agent {agent_id!r}; available agents: {known}")
        return agent

    def find(self, agent_id: str) -> AgentConfig | None:
        """The agent with this id, or None when this build retired it."""
        return self._by_id.get(agent_id)


__all__ = ["AgentCatalog", "AgentSummary", "UnknownAgent"]
