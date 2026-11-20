import asyncio
import json
import logging
import time
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from .base import Tool, ToolContext, ToolResult

logger = logging.getLogger(__name__)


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

    def specs(self, names: list[str]) -> list[dict[str, Any]]:
        return [item.spec() for item in self.select(names)]

    def _truncate(self, content: str) -> str:
        if len(content) <= self.max_output_chars:
            return content
        dropped = len(content) - self.max_output_chars
        return content[: self.max_output_chars] + f"\n...[truncate {dropped} chars]"

    async def call(
        self,
        name: str,
        args: dict[str, Any],
        ctx: ToolContext,
        *,
        available: set[str] | None = None,
    ) -> ToolResult:
        """Validate and run one tool call. Never raises for tool failures.

        `available` is the set the current agent profile may use. Registered
        tools outside that set are reported as unknown, not executed.
        """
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
                f"tool '{name}' returned unserializable output: {type(exc).__name__}: {exc}",
            )

        return ToolResult(
            content=self._truncate(content),
            details=result,
            duration_ms=elapsed_ms(),
        )
