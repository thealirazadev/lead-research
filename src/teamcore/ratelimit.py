"""Rate limits for the HTTP services.

``SQLRateLimiter`` counts requests per key in fixed windows in the shared database, so the limit
holds across every worker and replica. ``MemoryRateLimiter`` is a token bucket for one process,
holding at most ``max_keys`` buckets so a flood of distinct keys cannot exhaust memory.
Both answer ``hit(key)`` (count a request) and ``peek(key)`` (look without counting) with whether
the request may go ahead and, if not, how long to wait. Both are synchronous: call them from a
worker thread in async code (``teamcore.web`` does).
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from sqlalchemy import (
    Column,
    Engine,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    delete,
    select,
)
from sqlalchemy.dialects import postgresql, sqlite

from .db import coerce_engine
from .schema import CORE, ensure


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int = 0
    remaining: int = 0


class RateLimiter(Protocol):
    def hit(self, key: str) -> Decision: ...

    def peek(self, key: str) -> Decision: ...


@dataclass
class MemoryRateLimiter:
    """Token bucket: ``rate`` requests per ``per`` seconds, bursting up to ``rate``.

    Buckets are kept least-recently-used first; past ``max_keys`` the oldest is dropped. A dropped
    bucket was idle longest, so at worst that key starts again with a full bucket.
    """

    rate: int
    per: float = 60.0
    max_keys: int = 10_000
    _buckets: OrderedDict[str, tuple[float, float]] = field(default_factory=OrderedDict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        if self.rate < 1 or self.per <= 0 or self.max_keys < 1:
            raise ValueError("rate, per and max_keys must be positive")

    def _tokens(self, key: str, now: float) -> float:
        tokens, last = self._buckets.get(key, (float(self.rate), now))
        return min(float(self.rate), tokens + (now - last) * self.rate / self.per)

    def _wait(self, tokens: float) -> int:
        return max(1, math.ceil((1 - tokens) * self.per / self.rate))

    def hit(self, key: str) -> Decision:
        now = time.monotonic()
        with self._lock:
            tokens = self._tokens(key, now)
            allowed = tokens >= 1
            self._buckets[key] = (tokens - 1 if allowed else tokens, now)
            self._buckets.move_to_end(key)
            while len(self._buckets) > self.max_keys:
                self._buckets.popitem(last=False)
        if allowed:
            return Decision(True, 0, int(tokens - 1))
        return Decision(False, self._wait(tokens), 0)

    def peek(self, key: str) -> Decision:
        with self._lock:
            tokens = self._tokens(key, time.monotonic())
        if tokens >= 1:
            return Decision(True, 0, int(tokens))
        return Decision(False, self._wait(tokens), 0)


metadata = MetaData()
windows = Table(
    "rate_limit_windows",
    metadata,
    Column("key", String(200), nullable=False),
    Column("window", Integer, nullable=False),
    Column("hits", Integer, nullable=False),
    PrimaryKeyConstraint("key", "window"),
    Index("rate_limit_windows_window", "window"),
)


class SQLRateLimiter:
    """``limit`` requests per ``window`` seconds per key, shared through the database."""

    def __init__(self, database: Engine | str | Path | None, limit: int, window: int = 60) -> None:
        if limit < 1 or window < 1:
            raise ValueError("limit and window must be >= 1")
        self.engine, self._owned = coerce_engine(database)
        self.limit, self.window = limit, window
        ensure(self.engine, CORE)
        self._last_sweep = 0
        self._sweep_lock = threading.Lock()

    def close(self) -> None:
        if self._owned:
            self.engine.dispose()

    def hit(self, key: str, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        current = int(now // self.window)
        dialect = postgresql if self.engine.dialect.name == "postgresql" else sqlite
        statement = dialect.insert(windows).values(key=key[:200], window=current, hits=1)
        statement = statement.on_conflict_do_update(
            index_elements=[windows.c.key, windows.c.window],
            set_={"hits": windows.c.hits + 1},
        ).returning(windows.c.hits)
        with self.engine.begin() as conn:
            hits = int(conn.execute(statement).scalar_one())
        self._sweep(current)
        return self._decision(hits, current, now)

    def peek(self, key: str, now: float | None = None) -> Decision:
        now = time.time() if now is None else now
        current = int(now // self.window)
        with self.engine.connect() as conn:
            hits = conn.execute(
                select(windows.c.hits).where(
                    windows.c.key == key[:200], windows.c.window == current
                )
            ).scalar()
        return self._decision(int(hits or 0) + 1, current, now)

    def _decision(self, hits: int, current: int, now: float) -> Decision:
        if hits <= self.limit:
            return Decision(True, 0, self.limit - hits)
        return Decision(False, max(1, math.ceil((current + 1) * self.window - now)), 0)

    def _sweep(self, current: int) -> None:
        """Drop finished windows now and then, in a transaction of its own (indexed on window)
        so it never holds locks on the rows that requests are counting."""
        if current - self._last_sweep <= 10 or not self._sweep_lock.acquire(blocking=False):
            return
        try:
            self._last_sweep = current
            with self.engine.begin() as conn:
                conn.execute(delete(windows).where(windows.c.window < current - 1))
        finally:
            self._sweep_lock.release()
