from pathlib import Path, PurePosixPath

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.llm import ThinkingLevel


class AgentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1)
    description: str = ""
    hidden: bool = False
    model: str | None = None
    system_prompt: str = Field(min_length=1)
    tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    max_steps: int = Field(default=8, ge=1, le=50)
    temperature: float | None = Field(default=None, ge=0)
    max_tokens: int | None = Field(default=None, ge=1)
    context_window: int | None = Field(default=None, ge=1)
    reserve_tokens: int = Field(default=16384, ge=0)
    keep_recent_tokens: int = Field(default=20000, ge=1)
    thinking_level: ThinkingLevel | None = None

    @field_validator("skills")
    @classmethod
    def _skills_are_relative(cls, values: list[str]) -> list[str]:
        for value in values:
            path = PurePosixPath(value)
            if (
                not value.strip()
                or path.is_absolute()
                or value.startswith(("~", "@"))
                or ".." in path.parts
            ):
                raise ValueError(
                    f"skill path must be relative to the skills directory: {value!r}"
                )
        return values


def load_agent_config(path: Path | str) -> AgentConfig:
    """Read one agent's YAML definition; unknown keys are rejected."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"agent config must be a YAML mapping: {path}")
    return AgentConfig.model_validate(data)
