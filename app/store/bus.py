from __future__ import annotations

import inspect
import logging

from app.core.ids import DEFAULT_IDS, IdSource

from .events import (
    RunEvent,
    RunEventHandler,
    RunEventSubscription,
    RunEventType,
    validate_payload,
)

logger = logging.getLogger(__name__)


class EventBus:
    def __init__(self, *, ids: IdSource = DEFAULT_IDS) -> None:
        self._handlers: dict[RunEventSubscription, list[RunEventHandler]] = {}
        self._ids = ids

    def subscribe(
        self, event_type: RunEventSubscription, *handlers: RunEventHandler
    ) -> None:
        self._handlers.setdefault(event_type, []).extend(handlers)

    def start_run(self, session_id: str) -> RunEvents:
        return RunEvents(self, session_id=session_id, run_id=self._ids.new_id())

    async def publish(self, event: RunEvent) -> None:
        handlers = self._handlers.get(event.type, []) + self._handlers.get("*", [])
        for handler in handlers:
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception(
                    "event handler failed",
                    extra={
                        "event_id": event.id,
                        "event_type": event.type,
                        "session_id": event.session_id,
                        "run_id": event.run_id,
                        "seq": event.seq,
                        "handler": getattr(handler, "__qualname__", repr(handler)),
                    },
                )


class RunEvents:
    __slots__ = ("_bus", "_seq", "run_id", "session_id")

    def __init__(self, bus: EventBus, *, session_id: str, run_id: str) -> None:
        self._bus = bus
        self._seq = 0
        self.session_id = session_id
        self.run_id = run_id

    async def emit(self, event_type: RunEventType, **payload: object) -> RunEvent:
        self._seq += 1
        event = RunEvent(
            type=event_type,
            session_id=self.session_id,
            run_id=self.run_id,
            seq=self._seq,
            payload=validate_payload(event_type, dict(payload)),
        )
        await self._bus.publish(event)
        return event
