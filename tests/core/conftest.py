"""Fixtures for the core tests. Set TEST_DATABASE_URL to also run the stores on Postgres."""

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, text

from teamcore import make_engine

POSTGRES = os.environ.get("TEST_DATABASE_URL", "")


def reset_postgres(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))


@pytest.fixture(params=["sqlite", "postgres"])
def engine(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Engine]:
    if request.param == "postgres":
        if not POSTGRES:
            pytest.skip("TEST_DATABASE_URL not set")
        built = make_engine(POSTGRES)
        reset_postgres(built)
    else:
        built = make_engine(str(tmp_path_factory.mktemp("db") / "test.db"))
    yield built
    built.dispose()
