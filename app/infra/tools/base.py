import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel


@dataclass(slots=True)
class ToolResult:
    content: str
    is_error: bool = False
    details: Any = None
    duration_ms: float = 0.0


@dataclass(slots=True, frozen=True)
class ToolContext:
    session_id: str = ""


ToolHandler = Callable[[Any, ToolContext], Any | Awaitable[Any]]


@dataclass(slots=True, frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: ToolHandler
    timeout_s: float = 30.0
    max_output_chars: int | None = None

    def __post_init__(self) -> None:
        if self.timeout_s <= 0:
            raise ValueError("timeout_s must be positive")

        if self.max_output_chars is not None and self.max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")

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
    max_output_chars: int | None = None,
) -> Callable[[ToolHandler], Tool]:
    def wrap(handler: ToolHandler) -> Tool:
        return Tool(
            name=name,
            description=description,
            args_model=args_model,
            handler=handler,
            timeout_s=timeout_s,
            max_output_chars=max_output_chars,
        )

    return wrap
