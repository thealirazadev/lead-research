"""Database engines for the stores: SQLite for one host, Postgres for anything shared.

``DATABASE_URL`` picks the backend. ``postgresql://`` and ``postgres://`` URLs use psycopg 3.
SQLite files get WAL, foreign keys and a busy timeout; ``sqlite://`` (no path) is a private
throwaway database (a temporary file, removed with the engine), for tests and demos.

Store schemas are managed by migrations (``teamcore.schema``). ``create_tables`` is for tables
that are rebuildable caches shaped by configuration (such as a vector index whose dimension is a
setting). On Postgres it holds an advisory lock while it runs, so several workers or replicas
starting at once don't race to create the same table.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
import weakref
import zlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, MetaData, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError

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


def database_url(default: str, env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` (or ``DATABASE_URL_FILE``), else ``default``."""
    return normalise_url(secret("DATABASE_URL", env) or default)


def local_database(file_var: str, default: str, env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` when set (Postgres in production), else a SQLite file named by
    ``file_var`` (default ``default``), with its folder created."""
    env = os.environ if env is None else env
    if url := secret("DATABASE_URL", env):
        return url
    path = Path(env.get(file_var) or default)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def _scratch_engine() -> Engine:
    """A private, throwaway SQLite database. A file (deleted when the engine is collected) rather
    than ``:memory:``: an in-memory database lives in one connection, which two threads can't use
    at once, and stores are called from worker threads."""
    handle, name = tempfile.mkstemp(prefix="teamcore-", suffix=".db")
    os.close(handle)
    engine = make_engine(name)
    weakref.finalize(engine, _remove, name)
    return engine


def _remove(name: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            os.unlink(name + suffix)


def make_engine(url: str, *, pool_size: int = 5) -> Engine:
    url = normalise_url(url)
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        database = parsed.database or ""
        if database in ("", ":memory:"):
            return _scratch_engine()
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


_create_lock = threading.Lock()


def create_tables(metadata: MetaData, engine: Engine) -> None:
    """``metadata.create_all``, serialised across processes on Postgres. On SQLite, threads are
    serialised and a table another process created in the meantime is not an error."""
    if engine.dialect.name != "postgresql":
        with _create_lock:
            try:
                metadata.create_all(engine)
            except OperationalError as exc:
                if "already exists" not in str(exc):
                    raise
                metadata.create_all(engine)
        return
    key = zlib.crc32(",".join(sorted(metadata.tables)).encode())
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        metadata.create_all(conn)


def is_postgres(engine: Engine) -> bool:
    return engine.dialect.name == "postgresql"


def ping(engine: Engine) -> bool:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception:  # readiness probes report, they don't raise
        return False


def env_int(name: str, default: int, env: Mapping[str, str] | None = None) -> int:
    raw = (os.environ if env is None else env).get(name, "")
    return int(raw) if raw.strip() else default
