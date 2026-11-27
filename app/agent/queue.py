from __future__ import annotations

from collections import deque

from app.core.messages import UserMessage


class InputQueue:
    """Steering and follow-up messages for one running turn.

    One message is handed out per poll point. Draining all of them at once
    would let a burst skip the turn the user wanted to steer.
    """

    def __init__(self) -> None:
        self._steering: deque[UserMessage] = deque()
        self._follow_up: deque[UserMessage] = deque()

    def steer(self, text: str) -> None:
        self._steering.append(UserMessage(content=text))

    def follow_up(self, text: str) -> None:
        self._follow_up.append(UserMessage(content=text))

    def take_steering(self) -> list[UserMessage]:
        return [self._steering.popleft()] if self._steering else []

    def take_follow_up(self) -> list[UserMessage]:
        return [self._follow_up.popleft()] if self._follow_up else []

    def has_items(self) -> bool:
        return bool(self._steering or self._follow_up)

    def clear(self) -> None:
        self._steering.clear()
        self._follow_up.clear()


__all__ = ["InputQueue"]
