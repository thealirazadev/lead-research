"""Database engines for the stores: SQLite for one host, Postgres for anything shared.

``DATABASE_URL`` picks the backend. ``postgresql://`` and ``postgres://`` URLs use psycopg 3.
SQLite files get WAL, foreign keys and a busy timeout; ``sqlite://`` (no path) is an in-memory
database shared by every connection, for tests.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import StaticPool

from .secrets import secret


def normalise_url(url: str) -> str:
    """Accept plain file paths (SQLite) and the common ``postgres://`` spellings."""
    if url in ("", ":memory:"):
        return "sqlite://"
    if "://" not in url:
        return f"sqlite:///{Path(url).resolve()}"
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def database_url(default: str) -> str:
    """``DATABASE_URL`` (or ``DATABASE_URL_FILE``), else ``default``."""
    return normalise_url(secret("DATABASE_URL") or default)


def make_engine(url: str, *, pool_size: int = 5) -> Engine:
    url = normalise_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        database = parsed.database or ""
        if database in ("", ":memory:"):
            return create_engine(
                "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
            )
        Path(database).parent.mkdir(parents=True, exist_ok=True)
        engine = create_engine(url, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _pragmas(dbapi_connection: Any, _: Any) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

        return engine
    return create_engine(
        url,
        pool_size=pool_size,
        max_overflow=pool_size,
        pool_pre_ping=True,
        pool_recycle=1800,
    )


def coerce_engine(
    target: Engine | str | Path | None, default: str = "sqlite://"
) -> tuple[Engine, bool]:
    """An engine and whether the caller created it (and so should dispose of it)."""
    if isinstance(target, Engine):
        return target, False
    return make_engine(str(target) if target is not None else default), True


def is_postgres(engine: Engine) -> bool:
    return engine.dialect.name == "postgresql"


def ping(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:  # readiness probes report, they don't raise
        return False


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip() else default
