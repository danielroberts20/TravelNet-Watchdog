"""
Flapping detection: a service that is up one cycle and down the next never reaches the 3-failure alert and
resets every counter on each healthy cycle. This counts healthy<->unhealthy flips in a sliding window.
"""
from collections import deque


class FlapDetector:
    def __init__(self, window_s: float, min_transitions: int):
        self.window_s = window_s
        self.min_transitions = min_transitions
        self._flips: deque[float] = deque()
        self._last: bool | None = None

    def observe(self, healthy: bool, now: float) -> None:
        if self._last is not None and healthy != self._last:
            self._flips.append(now)
        self._last = healthy
        while self._flips and now - self._flips[0] > self.window_s:
            self._flips.popleft()

    @property
    def transitions(self) -> int:
        return len(self._flips)

    def is_flapping(self) -> bool:
        return len(self._flips) >= self.min_transitions
