import asyncio
import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from ..messages import Content, ContentBlock


@dataclass(slots=True)
class ToolResult:
    content: Content
    is_error: bool = False
    details: Any = None
    duration_ms: float = 0.0


@dataclass(frozen=True, slots=True)
class ToolOutput:
    """A tool result the handler builds itself, for images as well as text."""

    content: list[ContentBlock]
    details: Any = None


@dataclass(slots=True, frozen=True)
class ToolContext:
    """What a tool may know about the call it serves."""

    session_id: str = ""
    cwd: Path | None = None


class ToolFailure(Exception):
    """A tool's own failure: the model sees `content`, the run continues."""

    def __init__(self, content: str, details: Any = None) -> None:
        super().__init__(content)
        self.content = content
        self.details = details


ToolHandler = Callable[[Any, ToolContext], Any | Awaitable[Any]]
ResourceFn = Callable[[Any], tuple[list[str], list[str]]]


@dataclass(slots=True, frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    timeout_s: float = 30.0
    resources: ResourceFn | None = None

    def __post_init__(self) -> None:
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

        if not self.name.strip():
            raise ValueError("name cannot be empty")

        if not self.description.strip():
            raise ValueError("description cannot be empty")

    @property
    def is_async(self) -> bool:
        return inspect.iscoroutinefunction(self.handler)

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }

    async def run(self, args: BaseModel, ctx: ToolContext) -> Any:
        if self.is_async:
            return await self.handler(args, ctx)
        return await asyncio.to_thread(self.handler, args, ctx)


def tool(
    args_model: type[BaseModel],
    *,
    name: str,
    description: str,
    timeout_s: float = 30.0,
    resources: ResourceFn | None = None,
) -> Callable[[ToolHandler], Tool]:
    def wrap(handler: ToolHandler) -> Tool:
        return Tool(
            name=name,
            description=description,
            args_model=args_model,
            handler=handler,
            timeout_s=timeout_s,
            resources=resources,
        )

    return wrap


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}

        for item in tools:
            self.register(item)

    def register(self, item: Tool) -> None:
        if item.name in self._tools:
            raise ValueError(f"tool '{item.name}' is already registered")
        self._tools[item.name] = item

    def names(self) -> list[str]:
        """Every registered name, sorted."""
        return sorted(self._tools)

    def select(self, names: list[str]) -> list[Tool]:
        """The named tools, in the order asked for, without duplicates."""
        missing = [name for name in names if name not in self._tools]
        if missing:
            raise KeyError(
                f"unknown tool(s): {', '.join(missing)}; "
                f"registered: {', '.join(self.names())}"
            )
        return [self._tools[name] for name in dict.fromkeys(names)]


__all__ = [
    "ResourceFn",
    "Tool",
    "ToolContext",
    "ToolFailure",
    "ToolOutput",
    "ToolRegistry",
    "ToolResult",
    "tool",
]
