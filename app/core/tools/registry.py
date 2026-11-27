import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from ..truncate import truncate_head, truncate_tail

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolResult:
    content: str
    is_error: bool = False
    details: Any = None
    duration_ms: float = 0.0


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
    max_output_chars: int | None = None
    truncate: Literal["head", "tail", "none"] = "head"
    resources: ResourceFn | None = None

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
    truncate: Literal["head", "tail", "none"] = "head",
    resources: ResourceFn | None = None,
) -> Callable[[ToolHandler], Tool]:
    def wrap(handler: ToolHandler) -> Tool:
        return Tool(
            name=name,
            description=description,
            args_model=args_model,
            handler=handler,
            timeout_s=timeout_s,
            max_output_chars=max_output_chars,
            truncate=truncate,
            resources=resources,
        )

    return wrap


class ToolRegistry:
    def __init__(
        self,
        tools: Iterable[Tool] = (),
        *,
        max_output_chars: int = 8000,
    ) -> None:
        if max_output_chars <= 0:
            raise ValueError("max_output_chars must be positive")

        self.max_output_chars = max_output_chars
        self._tools: dict[str, Tool] = {}

        for item in tools:
            self.register(item)

    def register(self, item: Tool) -> None:
        if item.name in self._tools:
            raise ValueError(f"tool '{item.name}' is already registered")
        self._tools[item.name] = item

    def names(self) -> list[str]:
        return sorted(self._tools)

    def select(self, names: list[str]) -> list[Tool]:
        missing = [name for name in names if name not in self._tools]
        if missing:
            raise KeyError(
                f"unknown tool(s): {', '.join(missing)}; "
                f"registered: {', '.join(self.names())}"
            )
        return [self._tools[name] for name in dict.fromkeys(names)]

    def _truncate(
        self,
        content: str,
        max_chars: int | None = None,
        mode: Literal["head", "tail", "none"] = "head",
    ) -> str:
        if mode == "head":
            content = truncate_head(content).content
        elif mode == "tail":
            content = truncate_tail(content).content
        limit = max_chars if max_chars is not None else self.max_output_chars
        if len(content) <= limit:
            return content
        dropped = len(content) - limit
        kept = content[-limit:] if mode == "tail" else content[:limit]
        return kept + f"\n...[truncate {dropped} chars]"

    async def call(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        *,
        available: set[str] | None = None,
    ) -> ToolResult:
        started = time.perf_counter()

        def elapsed_ms() -> float:
            return (time.perf_counter() - started) * 1000

        def fail(msg: str) -> ToolResult:
            return ToolResult(
                content=self._truncate(msg),
                is_error=True,
                duration_ms=elapsed_ms(),
            )

        allowed_names = self.names() if available is None else sorted(available)
        item = self._tools.get(name)
        if item is None or (available is not None and name not in available):
            if allowed_names:
                detail = f"available tools: {', '.join(allowed_names)}"
            else:
                detail = "no tools are available"
            return fail(f"unknown tool '{name}', {detail}")

        try:
            parsed_args = item.args_model.model_validate(args)
        except ValidationError as exc:
            errors = exc.errors(include_url=False)
            return fail(
                f"invalid arguments for '{name}': "
                f"{json.dumps(errors, ensure_ascii=False, default=str)}",
            )

        try:
            result = await asyncio.wait_for(
                item.run(parsed_args, ctx), timeout=item.timeout_s
            )
        except TimeoutError:
            if item.is_async:
                detail = "the async handler was cancelled at its next await"
            else:
                detail = (
                    "the sync handler runs in a worker thread and cannot be stopped"
                )
            return fail(
                f"tool '{name}' timed out after {item.timeout_s}s: {detail}",
            )
        except ToolFailure as exc:
            return ToolResult(
                content=self._truncate(
                    exc.content, item.max_output_chars, item.truncate
                ),
                is_error=True,
                details=exc.details,
                duration_ms=elapsed_ms(),
            )
        except ValueError as exc:
            logger.info("tool '%s' rejected the inputs: %s", name, exc)
            return fail(f"tool '{name}' rejected the inputs: {exc}")
        except Exception as exc:
            logger.exception("tool '%s' raised", name)
            return fail(f"tool '{name}' failed: {type(exc).__name__}: {exc}")

        try:
            content = (
                result
                if isinstance(result, str)
                else json.dumps(result, ensure_ascii=False, default=str)
            )
        except Exception as exc:
            logger.exception("tool '%s' returned unserializable output", name)
            return fail(
                f"tool '{name}' returned unserializable output: "
                f"{type(exc).__name__}: {exc}",
            )

        return ToolResult(
            content=self._truncate(content, item.max_output_chars, item.truncate),
            details=result,
            duration_ms=elapsed_ms(),
        )


__all__ = [
    "ResourceFn",
    "Tool",
    "ToolContext",
    "ToolFailure",
    "ToolRegistry",
    "ToolResult",
    "tool",
]
