"""Rate limits for the HTTP services.

``SQLRateLimiter`` counts requests per key in fixed windows in the shared database, so the limit
holds across every worker and replica. ``MemoryRateLimiter`` is a token bucket for one process.
Both answer ``hit(key)`` with whether the request may go ahead and, if not, how long to wait.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from sqlalchemy import (
    Column,
    Engine,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    delete,
)
from sqlalchemy.dialects import postgresql, sqlite

from .db import coerce_engine


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int = 0
    remaining: int = 0


class RateLimiter(Protocol):
    def hit(self, key: str) -> Decision: ...


@dataclass
class MemoryRateLimiter:
    """Token bucket: ``rate`` requests per ``per`` seconds, bursting up to ``rate``."""

    rate: int
    per: float = 60.0
    _buckets: dict[str, tuple[float, float]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def hit(self, key: str) -> Decision:
        now = time.monotonic()
        refill = self.rate / self.per
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.rate), now))
            tokens = min(float(self.rate), tokens + (now - last) * refill)
            if tokens >= 1:
                self._buckets[key] = (tokens - 1, now)
                return Decision(True, 0, int(tokens - 1))
            self._buckets[key] = (tokens, now)
            return Decision(False, max(1, math.ceil((1 - tokens) / refill)), 0)


metadata = MetaData()
windows = Table(
    "rate_limit_windows",
    metadata,
    Column("key", String(200), nullable=False),
    Column("window", Integer, nullable=False),
    Column("hits", Integer, nullable=False),
    PrimaryKeyConstraint("key", "window"),
)


class SQLRateLimiter:
    """``limit`` requests per ``window`` seconds per key, shared through the database."""

    def __init__(self, database: Engine | str | Path | None, limit: int, window: int = 60) -> None:
        if limit < 1 or window < 1:
            raise ValueError("limit and window must be >= 1")
        self.engine, self._owned = coerce_engine(database)
        self.limit, self.window = limit, window
        metadata.create_all(self.engine)
        self._last_sweep = 0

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
            if current - self._last_sweep > 10:  # drop old windows now and then
                conn.execute(delete(windows).where(windows.c.window < current - 1))
                self._last_sweep = current
        if hits <= self.limit:
            return Decision(True, 0, self.limit - hits)
        retry_after = max(1, math.ceil((current + 1) * self.window - now))
        return Decision(False, retry_after, 0)
