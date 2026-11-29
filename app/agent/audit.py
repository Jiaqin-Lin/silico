"""Translate the agent's in-memory stream into durable run events.

The audit layer is the only place that assigns entry ids. Assistant messages
are held back until the turn ends: a recovery turn can then drop the failed
answer instead of writing it to the transcript. The kernel never sees
`RunEvent` or the store.
"""

from __future__ import annotations

from typing import Any, Literal

from app.core.events import (
    AgentEvent,
    MessageEnd,
    MessageStart,
    MessageUpdate,
    ToolExecutionEnd,
    ToolExecutionStart,
    TurnEnd,
    TurnStart,
)
from app.core.ids import DEFAULT_IDS, IdSource
from app.core.messages import AssistantMessage, Message, ToolResultMessage, Usage
from app.store.bus import EventBus, RunEvents
from app.store.events import CompactionReason
from app.store.session import MessageEntry, SessionStore


class Auditor:
    def __init__(
        self, *, store: SessionStore, bus: EventBus, ids: IdSource = DEFAULT_IDS
    ) -> None:
        self._store = store
        self._bus = bus
        self._ids = ids
        self._run: RunEvents | None = None
        self._session_id = ""
        self._step = 0
        self._message_id: str | None = None
        self._pending: tuple[Message, str] | None = None
        self._tool_ends: dict[str, ToolExecutionEnd] = {}

    @property
    def run_id(self) -> str:
        return self._require_run().run_id

    @property
    def step(self) -> int:
        return self._step

    async def start_run(
        self,
        session_id: str,
        *,
        agent: str,
        input: str,
        request: dict[str, Any],
        current_entry_id: str | None,
    ) -> None:
        self._session_id = session_id
        self._run = self._bus.start_run(session_id)
        await self._require_run().emit(
            "run_started",
            agent=agent,
            input=input,
            request=request,
            current_entry_id=current_entry_id,
        )

    async def handle(self, event: AgentEvent) -> None:
        if isinstance(event, TurnStart):
            self._step += 1
            await self._require_run().emit("turn_start", step=self._step)
            return
        if isinstance(event, TurnEnd):
            await self.flush()
            await self._require_run().emit(
                "turn_end",
                step=self._step,
                stop_reason=event.message.stop_reason,
            )
            return
        if isinstance(event, MessageStart):
            self._message_id = self._ids.new_id()
            if not isinstance(event.message, ToolResultMessage):
                await self._require_run().emit(
                    "message_start",
                    step=self._step,
                    message_id=self._message_id,
                    message=event.message.model_dump(mode="json"),
                )
            return
        if isinstance(event, MessageUpdate):
            if self._message_id is not None:
                await self._require_run().emit(
                    "message_delta",
                    step=self._step,
                    message_id=self._message_id,
                    kind=event.delta.kind,
                    delta=event.delta.text,
                )
            return
        if isinstance(event, MessageEnd):
            await self._finish_message(event.message)
            return
        if isinstance(event, ToolExecutionStart):
            await self._require_run().emit(
                "tool_started",
                step=self._step,
                tool_call_id=event.tool_call_id,
                tool_name=event.tool_name,
                arguments=event.arguments,
            )
            return
        if isinstance(event, ToolExecutionEnd):
            self._tool_ends[event.tool_call_id] = event
            return

    async def flush(self) -> None:
        """Write the assistant message held back for the current turn."""
        if self._pending is None:
            return
        message, entry_id = self._pending
        self._pending = None
        await self._store.append(
            self._session_id, [MessageEntry.of(message, entry_id=entry_id)]
        )

    def discard_pending(self) -> None:
        """Drop the held-back assistant message; a recovery turn replaces it."""
        self._pending = None

    async def announce_message_end(self, message: Message) -> None:
        """Emit a message_end without storing the message."""
        self.discard_pending()
        await self._emit_message_end(message)

    async def finish_run(
        self,
        *,
        stop_reason: str,
        output: str,
        steps: int,
        usage: Usage,
        duration_ms: float,
    ) -> None:
        await self.flush()
        await self._require_run().emit(
            "run_finished",
            stop_reason=stop_reason,
            output=output,
            steps=steps,
            usage=usage.model_dump(mode="json"),
            duration_ms=duration_ms,
        )

    async def fail_run(
        self,
        *,
        error_message: str,
        error: dict[str, Any] | None,
        steps: int,
        duration_ms: float,
    ) -> None:
        await self.flush()
        await self._require_run().emit(
            "run_failed",
            error_message=error_message,
            error=error,
            steps=steps,
            duration_ms=duration_ms,
        )

    async def cancel_run(
        self,
        *,
        output: str,
        steps: int,
        usage: Usage,
        duration_ms: float,
    ) -> None:
        await self.flush()
        await self._require_run().emit(
            "run_cancelled",
            stop_reason="aborted",
            output=output,
            steps=steps,
            usage=usage.model_dump(mode="json"),
            duration_ms=duration_ms,
        )

    async def compaction_start(self, *, step: int, reason: CompactionReason) -> None:
        await self._require_run().emit("compaction_start", step=step, reason=reason)

    async def compaction_end(
        self,
        *,
        step: int,
        reason: CompactionReason,
        tokens_before: int,
        tokens_after: int | None = None,
        will_retry: bool = False,
        error_message: str | None = None,
    ) -> None:
        await self._require_run().emit(
            "compaction_end",
            step=step,
            reason=reason,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            will_retry=will_retry,
            error_message=error_message,
        )

    async def queue_update(
        self,
        *,
        kind: Literal["steering", "follow_up"],
        taken: int,
        pending: int,
        epoch: int,
    ) -> None:
        await self._require_run().emit(
            "queue_update",
            step=self._step,
            kind=kind,
            taken=taken,
            pending=pending,
            epoch=epoch,
        )

    async def _finish_message(self, message: Message) -> None:
        entry_id = self._message_id or self._ids.new_id()
        if isinstance(message, ToolResultMessage):
            await self.flush()
            await self._store.append(
                self._session_id, [MessageEntry.of(message, entry_id=entry_id)]
            )
            end = self._tool_ends.pop(message.tool_call_id, None)
            if end is not None:
                await self._require_run().emit(
                    "tool_finished",
                    step=self._step,
                    tool_call_id=end.tool_call_id,
                    tool_name=end.tool_name,
                    message_id=entry_id,
                    is_error=end.is_error,
                    content=end.content,
                    duration_ms=end.duration_ms,
                )
            return
        if isinstance(message, AssistantMessage):
            self._pending = (message, entry_id)
            await self._emit_message_end(message, message_id=entry_id)
            return
        await self._store.append(
            self._session_id, [MessageEntry.of(message, entry_id=entry_id)]
        )
        await self._emit_message_end(message, message_id=entry_id)

    async def _emit_message_end(
        self, message: Message, *, message_id: str | None = None
    ) -> None:
        await self._require_run().emit(
            "message_end",
            step=self._step,
            message_id=message_id or self._message_id or self._ids.new_id(),
            message=message.model_dump(mode="json"),
        )

    def _require_run(self) -> RunEvents:
        if self._run is None:
            raise RuntimeError("the auditor has not started a run")
        return self._run


__all__ = ["Auditor"]
