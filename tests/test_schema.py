"""The lead-research migrations build exactly the tables the code defines, on SQLite and
Postgres."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from lead_research.cli import main
from lead_research.crm import CRM
from lead_research.schema import HISTORIES, LEADS
from teamcore import make_engine, schema

POSTGRES = os.environ.get("TEST_DATABASE_URL", "")


@pytest.fixture(params=["sqlite", "postgres"])
def engine(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Engine]:
    if request.param == "postgres":
        if not POSTGRES:
            pytest.skip("TEST_DATABASE_URL not set")
        built = make_engine(POSTGRES)
        with built.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
    else:
        built = make_engine(str(tmp_path / "team.db"))
    yield built
    built.dispose()


def test_migrations_match_the_tables(engine: Engine) -> None:
    for history in HISTORIES:
        schema.upgrade(engine, history)
        assert schema.differences(engine, history) == []
    schema.downgrade(engine, LEADS, "base")
    schema.upgrade(engine, LEADS)
    assert schema.differences(engine, LEADS) == []


def test_a_database_made_by_create_all_is_taken_over(engine: Engine) -> None:
    for metadata in LEADS.metadata():
        metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO suppressions (email, reason, created_at) "
                "VALUES ('a@example.com', 'bounce', 'now')"
            )
        )
    CRM(engine)
    assert schema.is_current(engine, LEADS)
    assert schema.differences(engine, LEADS) == []
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM suppressions")).scalar() == 1


def test_db_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", str(tmp_path / "cli.db"))
    assert main(["db", "check"]) == 1
    assert main(["db", "upgrade"]) == 0
    assert main(["db", "check"]) == 0
    out = capsys.readouterr().out
    assert "teamcore: teamcore_0001 (current)" in out
    assert "lead_research: lead_research_0001 (current)" in out
