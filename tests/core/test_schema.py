"""Migrations: the histories produce exactly the tables the code defines, take over databases made
before migrations existed, and run safely from several threads at once."""

import argparse
import shutil
import threading
from pathlib import Path

import pytest
from sqlalchemy import Column, Engine, Integer, MetaData, String, Table, inspect, text

from teamcore import ApprovalStore, SchemaNotReady, SQLRateLimiter, make_engine, schema
from teamcore.schema import CORE, Migrations


def tables(engine: Engine) -> set[str]:
    return set(inspect(engine).get_table_names())


def test_upgrade_builds_exactly_the_defined_tables(engine: Engine) -> None:
    assert schema.current(engine, CORE) == frozenset()
    schema.upgrade(engine, CORE)
    assert schema.is_current(engine, CORE)
    assert schema.differences(engine, CORE) == []
    assert {"approvals", "rate_limit_windows", "teamcore_schema_version"} <= tables(engine)


def test_a_database_made_by_create_all_is_taken_over(engine: Engine) -> None:
    for metadata in CORE.metadata():
        metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO approvals (id, kind, subject, payload, payload_hash, status, "
                "created_at) VALUES ('a1', 'k', 's', '{}', 'h', 'pending', 'now')"
            )
        )
    store = ApprovalStore(engine)
    assert store.get("a1").kind == "k"
    assert schema.is_current(engine, CORE)
    assert schema.differences(engine, CORE) == []


def test_downgrade_to_base_and_back(engine: Engine) -> None:
    schema.upgrade(engine, CORE)
    schema.downgrade(engine, CORE, "base")
    assert not {"approvals", "rate_limit_windows"} & tables(engine)
    assert schema.current(engine, CORE) == frozenset()
    schema.upgrade(engine, CORE)
    assert schema.differences(engine, CORE) == []


def test_other_tables_in_the_database_are_left_alone(engine: Engine) -> None:
    other = MetaData()
    Table("someone_elses", other, Column("id", Integer, primary_key=True))
    other.create_all(engine)
    schema.upgrade(engine, CORE)
    assert schema.differences(engine, CORE) == []
    assert "someone_elses" in tables(engine)


def test_with_auto_migrate_off_stores_refuse_an_old_schema(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DB_AUTO_MIGRATE", "false")
    with pytest.raises(SchemaNotReady, match="db upgrade"):
        ApprovalStore(engine)
    schema.upgrade(engine, CORE)
    ApprovalStore(engine).request("k", "s", {"a": 1})


def test_ensure_runs_once_per_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = make_engine("sqlite://")
    runs: list[str] = []
    real = schema.upgrade

    def counting(e: Engine, m: Migrations, revision: str = "head") -> None:
        runs.append(m.name)
        real(e, m, revision)

    monkeypatch.setattr(schema, "upgrade", counting)
    ApprovalStore(engine)
    SQLRateLimiter(engine, limit=5)
    ApprovalStore(engine)
    assert runs == ["teamcore"]
    engine.dispose()


def test_concurrent_upgrades_take_turns(engine: Engine) -> None:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            schema.upgrade(engine, CORE)
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert schema.is_current(engine, CORE)


def test_auto_migrate_setting() -> None:
    assert schema.auto_migrate({})
    assert schema.auto_migrate({"DB_AUTO_MIGRATE": "true"})
    for off in ("0", "false", "No", " off "):
        assert not schema.auto_migrate({"DB_AUTO_MIGRATE": off})


def cli(*argv: str) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    schema.add_cli(parser.add_subparsers(dest="command", required=True))
    return parser.parse_args(argv)


def test_cli_upgrade_check_current_and_downgrade(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    engine = make_engine(str(tmp_path / "cli.db"))
    assert schema.run_cli(cli("db", "check"), engine, [CORE]) == 1
    assert "none (behind)" in capsys.readouterr().out
    assert schema.run_cli(cli("db", "upgrade"), engine, [CORE]) == 0
    assert "teamcore: teamcore_0001" in capsys.readouterr().out
    assert schema.run_cli(cli("db", "check"), engine, [CORE]) == 0
    assert schema.run_cli(cli("db", "current"), engine, [CORE]) == 0
    assert "teamcore_0001 (current)" in capsys.readouterr().out
    assert schema.run_cli(cli("db", "downgrade", "nope", "base"), engine, [CORE]) == 2
    assert schema.run_cli(cli("db", "downgrade", "teamcore", "base"), engine, [CORE]) == 0
    assert schema.current(engine, CORE) == frozenset()
    engine.dispose()


def test_cli_revision_autogenerates_the_next_migration(tmp_path: Path) -> None:
    directory = tmp_path / "migrations"
    shutil.copytree(CORE.directory, directory, ignore=shutil.ignore_patterns("__pycache__"))
    extra = MetaData()
    Table(
        "notes",
        extra,
        Column("id", Integer, primary_key=True),
        Column("body", String(100), nullable=False),
    )
    history = Migrations("teamcore", directory, lambda: (*CORE.metadata(), extra))
    engine = make_engine(str(tmp_path / "dev.db"))
    schema.upgrade(engine, history)
    assert len(schema.differences(engine, history)) == 1

    args = cli("db", "revision", "teamcore", "-m", "add notes", "--autogenerate")
    assert schema.run_cli(args, engine, [history]) == 0
    written = directory / "versions" / "teamcore_0002_add_notes.py"
    source = written.read_text()
    assert "op.create_table('notes'" in source or 'op.create_table("notes"' in source
    assert "down_revision: str | None = 'teamcore_0001'" in source

    schema.upgrade(engine, history)
    assert schema.current(engine, history) == frozenset({"teamcore_0002"})
    assert schema.differences(engine, history) == []
    engine.dispose()


def test_migrations_run_only_through_teamcore() -> None:
    from alembic import command

    with pytest.raises(RuntimeError, match=r"teamcore\.schema"):
        command.upgrade(CORE.config(), "head")
