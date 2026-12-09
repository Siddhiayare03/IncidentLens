"""Spending controls: a calls-per-hour limit and cost estimates.

The limit is kept in memory, per investigator process: a restart resets it. That is enough to
stop a loop or a burst of clicks from running up a bill; the hard monthly cap belongs in the
Anthropic Console (a spending limit), which no code here can bypass.
"""

import math
import threading
import time
from collections import deque

# US dollars per million tokens (input, output), from Anthropic's model catalogue (2026-12).
# Thinking tokens are billed as output. A model not listed here gets no cost estimate.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
}

CHARS_PER_TOKEN = 4   # a rough rule for English text and JSON; the real count comes from the API


def estimate_tokens(text: str) -> int:
    """Rough token count of a text, without calling anything."""
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """Dollars for one call, or None if the model's price is not known."""
    price = PRICES_PER_MTOK.get(model)
    if price is None:
        return None
    return round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 6)


class CallBudget:
    """Allows at most `max_per_hour` calls in any rolling hour. 0 means no calls at all."""

    WINDOW_SECONDS = 3600.0

    def __init__(self, max_per_hour: int, clock=time.monotonic) -> None:
        self.max_per_hour = max_per_hour
        self._clock = clock
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        """Count one call if the limit allows it. False: over the limit, don't call."""
        with self._lock:
            now = self._clock()
            while self._calls and now - self._calls[0] >= self.WINDOW_SECONDS:
                self._calls.popleft()
            if len(self._calls) >= self.max_per_hour:
                return False
            self._calls.append(now)
            return True

    def used(self) -> int:
        with self._lock:
            now = self._clock()
            return sum(1 for t in self._calls if now - t < self.WINDOW_SECONDS)
