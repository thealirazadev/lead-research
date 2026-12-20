"""Hard limits: a per-run budget on model calls and tokens, and bounded revise loops."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .llm import Usage


class BudgetExceeded(Exception):
    """The run used up its model calls or tokens. Nothing further is sent to the model."""


@dataclass
class Budget:
    """Counts model calls and tokens for one run and refuses calls past the limits.

    ``check()`` runs before every call; ``charge()`` after it. A reply's size is only known once it
    arrives, so the last call can take the token total past ``max_tokens``; the next one is refused.
    """

    max_calls: int = 50
    max_tokens: int | None = None
    calls: int = 0
    tokens: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def check(self, agent: str) -> None:
        with self._lock:
            if self.calls >= self.max_calls:
                raise BudgetExceeded(f"{agent}: model call limit of {self.max_calls} reached")
            if self.max_tokens is not None and self.tokens >= self.max_tokens:
                raise BudgetExceeded(f"{agent}: token limit of {self.max_tokens} reached")
            self.calls += 1

    def charge(self, usage: Usage) -> None:
        with self._lock:
            self.tokens += usage.total


class IterationLimit(Exception):
    """A revise or fix loop hit its cap without reaching an accepted result."""


def attempts(limit: int) -> range:
    """``for attempt in attempts(3)`` reads better than a bare range at a loop with a hard cap."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    return range(1, limit + 1)
