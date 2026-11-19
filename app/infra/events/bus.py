import inspect
import logging
from .types import Event, EventType, EventSubscription, EventHandler

logger = logging.getLogger(__name__)

class EventBus:

    def __init__(self) -> None:
        self._handlers: dict[EventSubscription, list[EventHandler]] = {}

    def subscribe(self, event_type: EventSubscription, *handlers: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).extend(handlers)

    async def emit(self, event_type: EventType, run_id: str, **data) -> None:
        event = Event(type=event_type, run_id=run_id, data=data)

        handlers = self._handlers.get(event_type, []) + self._handlers.get("*", [])

        for handler in handlers:
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception(
                    "event handler failed",
                    extra={
                        "type": type,
                        "run_id": run_id,
                        "handler": getattr(handler, "__qualname__", repr(handler)),
                    }
                )
                
