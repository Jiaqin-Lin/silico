from __future__ import annotations

from collections import deque

from app.core.messages import UserMessage


class Interjections:
    def __init__(self) -> None:
        self._steering: deque[UserMessage] = deque()
        self._follow_up: deque[UserMessage] = deque()

    def steer(self, text: str) -> None:
        self._steering.append(UserMessage(content=text))

    def follow_up(self, text: str) -> None:
        self._follow_up.append(UserMessage(content=text))

    def next_steering(self) -> UserMessage | None:
        return self._steering.popleft() if self._steering else None

    def next_follow_up(self) -> UserMessage | None:
        return self._follow_up.popleft() if self._follow_up else None
