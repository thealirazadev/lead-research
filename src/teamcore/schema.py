"""Schema migrations for the stores, with Alembic.

Every part that owns tables keeps its own migration history next to its code: the core in
``teamcore/migrations`` (approvals, rate limit windows) and each team in
``<team>/migrations``. Each history records its revision in its own version table
(``<name>_schema_version``), so the vendored core and a team change their schemas independently
and the core's migrations stay identical in every repository.

Stores call :func:`ensure` with the engine they were given. By default (``DB_AUTO_MIGRATE``
unset or true) that upgrades the schema to the latest revision, once per engine and process.
On Postgres the upgrade runs in one transaction under an advisory lock, so replicas or workers
starting together take turns and the losers find nothing left to do; on SQLite, threads and
processes on the same host take turns through a lock file next to the database.

With ``DB_AUTO_MIGRATE=false`` stores only check that the schema is current and refuse to start
otherwise; run ``<team> db upgrade`` as a release step instead (the usual setup when the
application's database role should not be able to change the schema).

Databases created before migrations existed (with ``create_all``) need nothing special: the
first revision of each history creates only the tables that are missing, so on such a database
it records the revision and changes nothing.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import re
import threading
import weakref
import zlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, MetaData, text

_FALSE = {"0", "false", "no", "off"}


class SchemaNotReady(RuntimeError):
    """The database schema is behind the code and automatic migration is turned off."""


@dataclass(frozen=True)
class Migrations:
    """One migration history: ``name`` (a Python identifier) also names its version table and
    prefixes its revision ids; ``metadata`` returns the tables the history must produce."""

    name: str
    directory: Path
    metadata: Callable[[], Sequence[MetaData]]

    @property
    def version_table(self) -> str:
        return f"{self.name}_schema_version"

    def config(self, connection: Connection | None = None) -> Config:
        cfg = Config()
        cfg.set_main_option("script_location", str(self.directory))
        cfg.set_main_option("file_template", "%%(rev)s_%%(slug)s")
        cfg.attributes["migrations"] = self
        if connection is not None:
            cfg.attributes["connection"] = connection
        return cfg

    def target(self) -> MetaData:
        """The tables this history owns, as one MetaData (for comparisons)."""
        merged = MetaData()
        for metadata in self.metadata():
            for table in metadata.tables.values():
                table.to_metadata(merged)
        return merged

    def heads(self) -> frozenset[str]:
        return _heads(self.directory)


@functools.cache
def _heads(directory: Path) -> frozenset[str]:
    cfg = Config()
    cfg.set_main_option("script_location", str(directory))
    return frozenset(ScriptDirectory.from_config(cfg).get_heads())


def _core_metadata() -> Sequence[MetaData]:
    from . import approvals, ratelimit

    return (approvals.metadata, ratelimit.metadata)


CORE = Migrations("teamcore", Path(__file__).resolve().parent / "migrations", _core_metadata)


def auto_migrate(env: Mapping[str, str] | None = None) -> bool:
    raw = (os.environ if env is None else env).get("DB_AUTO_MIGRATE", "")
    return raw.strip().lower() not in _FALSE


def _context(connection: Connection, migrations: Migrations) -> MigrationContext:
    return MigrationContext.configure(connection, opts=context_options(connection, migrations))


def context_options(connection: Connection, migrations: Migrations) -> dict[str, Any]:
    """Options shared by migration runs and schema comparisons."""

    owned = set(migrations.target().tables)

    def include_object(
        _object: Any, name: str | None, type_: str, reflected: bool, _compare_to: Any
    ) -> bool:
        # Tables of other histories (and anything else in the database) aren't ours to drop.
        return not (type_ == "table" and reflected and name not in owned)

    return {
        "version_table": migrations.version_table,
        "render_as_batch": connection.dialect.name == "sqlite",
        "compare_type": True,
        "include_object": include_object,
    }


def run_env() -> None:
    """The body of every history's ``env.py``."""
    from alembic import context

    migrations: Migrations = context.config.attributes["migrations"]
    connection: Connection | None = context.config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("run migrations through teamcore.schema (`<team> db ...`)")
    context.configure(
        connection=connection,
        target_metadata=migrations.target(),
        **context_options(connection, migrations),
    )
    with context.begin_transaction():
        context.run_migrations()


_thread_lock = threading.RLock()


@contextlib.contextmanager
def _sqlite_file_lock(engine: Engine) -> Iterator[None]:
    database = engine.url.database or ""
    try:
        import fcntl
    except ImportError:  # Windows: threads still take turns
        yield
        return
    with open(f"{database}.migrate-lock", "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def _exclusive(engine: Engine, migrations: Migrations) -> Iterator[Connection]:
    """A connection in a transaction that no other migration run holds at the same time."""
    with _thread_lock, contextlib.ExitStack() as stack:
        if engine.dialect.name == "sqlite" and engine.url.database not in (None, "", ":memory:"):
            stack.enter_context(_sqlite_file_lock(engine))
        conn = stack.enter_context(engine.begin())
        if engine.dialect.name == "postgresql":
            key = zlib.crc32(migrations.version_table.encode())
            conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        yield conn


def upgrade(engine: Engine, migrations: Migrations, revision: str = "head") -> None:
    with _exclusive(engine, migrations) as conn:
        command.upgrade(migrations.config(conn), revision)


def downgrade(engine: Engine, migrations: Migrations, revision: str) -> None:
    with _exclusive(engine, migrations) as conn:
        command.downgrade(migrations.config(conn), revision)


def current(engine: Engine, migrations: Migrations) -> frozenset[str]:
    """The revisions the database is at (empty before the first migration)."""
    with engine.connect() as conn:
        return frozenset(_context(conn, migrations).get_current_heads())


def is_current(engine: Engine, migrations: Migrations) -> bool:
    return current(engine, migrations) == migrations.heads()


def differences(engine: Engine, migrations: Migrations) -> list[Any]:
    """How the database differs from the tables the code defines (empty when they agree)."""
    with engine.connect() as conn:
        return list(compare_metadata(_context(conn, migrations), migrations.target()))


_ready: weakref.WeakKeyDictionary[Engine, set[str]] = weakref.WeakKeyDictionary()


def ensure(engine: Engine, migrations: Migrations, env: Mapping[str, str] | None = None) -> None:
    """Make sure the schema is current before a store uses ``engine`` (see the module notes)."""
    with _thread_lock:
        done = _ready.setdefault(engine, set())
        if migrations.name in done:
            return
        if auto_migrate(env):
            upgrade(engine, migrations)
        elif not is_current(engine, migrations):
            at = ", ".join(sorted(current(engine, migrations))) or "no revision"
            raise SchemaNotReady(
                f"the {migrations.name} tables are at {at}, the code needs "
                f"{', '.join(sorted(migrations.heads()))}: run `db upgrade` first "
                "(or unset DB_AUTO_MIGRATE to migrate on startup)"
            )
        done.add(migrations.name)


def _next_revision(migrations: Migrations) -> str:
    numbers = [
        int(match.group(1))
        for path in (migrations.directory / "versions").glob("*.py")
        if (match := re.match(rf"{migrations.name}_(\d+)_", path.name))
    ]
    return f"{migrations.name}_{max(numbers, default=0) + 1:04d}"


def add_cli(sub: Any) -> None:
    """Add ``db upgrade|downgrade|current|check|revision`` to an argparse subparsers object."""
    db = sub.add_parser("db", help="database schema migrations")
    actions = db.add_subparsers(dest="db_command", required=True)
    up = actions.add_parser("upgrade", help="migrate every history to its latest revision")
    up.add_argument("revision", nargs="?", default="head")
    down = actions.add_parser("downgrade", help="step one history back")
    down.add_argument("history")
    down.add_argument("revision", help="a revision id, -1, or base")
    actions.add_parser("current", help="print the revision each history is at")
    actions.add_parser("check", help="exit 1 unless every history is at its latest revision")
    rev = actions.add_parser("revision", help="write a new migration (for developers)")
    rev.add_argument("history")
    rev.add_argument("-m", "--message", required=True)
    rev.add_argument(
        "--autogenerate", action="store_true", help="compare the code's tables to the database"
    )


def run_cli(args: argparse.Namespace, engine: Engine, histories: Sequence[Migrations]) -> int:
    by_name = {m.name: m for m in histories}
    if args.db_command == "upgrade":
        for migrations in histories:
            upgrade(engine, migrations, args.revision)
            print(f"{migrations.name}: {', '.join(sorted(current(engine, migrations)))}")
        return 0
    if args.db_command in ("downgrade", "revision") and args.history not in by_name:
        print(f"unknown history {args.history!r}; choose from {', '.join(by_name)}")
        return 2
    if args.db_command == "downgrade":
        downgrade(engine, by_name[args.history], args.revision)
        return 0
    if args.db_command == "revision":
        migrations = by_name[args.history]
        with _exclusive(engine, migrations) as conn:
            command.revision(
                migrations.config(conn),
                message=args.message,
                autogenerate=args.autogenerate,
                rev_id=_next_revision(migrations),
            )
        _heads.cache_clear()
        return 0
    behind = 0
    for migrations in histories:
        at = current(engine, migrations)
        state = "current" if at == migrations.heads() else "behind"
        behind += state == "behind"
        print(f"{migrations.name}: {', '.join(sorted(at)) or 'none'} ({state})")
    return 1 if args.db_command == "check" and behind else 0
