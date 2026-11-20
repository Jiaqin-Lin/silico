from __future__ import annotations

import inspect
import logging

from app.core.ids import new_id

from .types import Event, EventHandler, EventSubscription, EventType

logger = logging.getLogger(__name__)


class EventBus:
    def __init__(self) -> None:
        self._handlers: dict[EventSubscription, list[EventHandler]] = {}

    def subscribe(self, event_type: EventSubscription, *handlers: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).extend(handlers)

    def unsubscribe(
        self, event_type: EventSubscription, *handlers: EventHandler
    ) -> None:
        registered = self._handlers.get(event_type)
        if registered is None:
            return
        for handler in handlers:
            registered[:] = [item for item in registered if item != handler]
        if not registered:
            self._handlers.pop(event_type, None)

    def start_run(self, session_id: str) -> RunEvents:
        return RunEvents(self, session_id=session_id, run_id=new_id())

    async def publish(self, event: Event) -> None:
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

    async def emit(self, event_type: EventType, **data: object) -> Event:
        self._seq += 1
        event = Event(
            type=event_type,
            session_id=self.session_id,
            run_id=self.run_id,
            seq=self._seq,
            data=dict(data),
        )
        await self._bus.publish(event)
        return event
