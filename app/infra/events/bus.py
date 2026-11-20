import inspect
import logging

from .types import Event, EventHandler, EventSubscription, EventType

logger = logging.getLogger(__name__)


class EventBus:
    """Fan out loop events to subscribers, numbered per session.

    A failing subscriber is logged and skipped so it cannot abort a run.
    """

    def __init__(self) -> None:
        self._handlers: dict[EventSubscription, list[EventHandler]] = {}
        self._seq: dict[str, int] = {}

    def subscribe(self, event_type: EventSubscription, *handlers: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).extend(handlers)

    # def unsubscribe(
    #     self, event_type: EventSubscription, *handlers: EventHandler
    # ) -> None:
    #     registered = self._handlers.get(event_type)
    #     if registered is None:
    #         return
    #     for handler in handlers:
    #         registered[:] = [item for item in registered if item != handler]
    #     if not registered:
    #         self._handlers.pop(event_type, None)

    async def emit(
        self, event_type: EventType, session_id: str, **data: object
    ) -> None:
        """Number the event, then hand it to every subscriber.

        Numbering lives in memory, so it restarts with the process. A sink that
        outlives the process must compare against the last seq it stored.
        """
        seq = self._seq.get(session_id, 0) + 1
        self._seq[session_id] = seq

        event = Event(type=event_type, session_id=session_id, seq=seq, data=dict(data))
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
                        "event_type": event_type,
                        "session_id": session_id,
                        "seq": seq,
                        "handler": getattr(handler, "__qualname__", repr(handler)),
                    },
                )
