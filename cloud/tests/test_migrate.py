"""The upgrade the live server runs when it starts, on SQLite and, in CI, on Postgres."""
import logging
import os

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

import cloud.db.session as db_session
from cloud.api.app import app
from cloud.db import migrate
from cloud.db.models import Base

POSTGRES = os.getenv("TEST_POSTGRES_URL")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.skipif(not POSTGRES, reason="CI only"))])
def engine(request, tmp_path):
    engine = create_engine(POSTGRES if request.param == "postgres" else f"sqlite:///{tmp_path}/test.db")
    yield engine
    with engine.begin() as connection:
        if request.param == "postgres":
            connection.execute(text("DROP SCHEMA public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
    engine.dispose()


def old_database(engine, monkeypatch, stamped):
    """The first version's tables, with a paired laptop."""
    with monkeypatch.context() as m:
        real = command.upgrade
        m.setattr(command, "upgrade", lambda config, _: real(config, migrate.INITIAL))
        migrate.upgrade(engine)
    with engine.begin() as connection:
        for statement in (
            "INSERT INTO families VALUES ('f', 'p@test.com', 'x', '2026-12-01')",
            "INSERT INTO devices VALUES ('d', 'f', 'Laptop', 'token', NULL, '2026-12-01')",
            "INSERT INTO child_users VALUES ('u', 'd', 'alex')",
            "INSERT INTO daily_usage_mirror VALUES ('r', 'u', '2026-12-28', 3600, '2026-12-28')",
        ):
            connection.execute(text(statement))
        if not stamped:
            connection.execute(text("DROP TABLE alembic_version"))


def assert_current(engine):
    with engine.connect() as connection:
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []


def test_new_database(engine):
    migrate.upgrade(engine)
    assert_current(engine)


@pytest.mark.parametrize("stamped", [True, False])
def test_old_database_keeps_its_data(engine, monkeypatch, stamped):
    old_database(engine, monkeypatch, stamped)
    migrate.upgrade(engine)
    migrate.upgrade(engine)  # every start
    assert_current(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT username, child_id FROM child_users")).all() == [("alex", None)]
        assert connection.execute(text("SELECT total_seconds FROM daily_usage_mirror")).scalar() == 3600
        # What the previous server version writes while both run
        connection.execute(text("INSERT INTO child_users (id, device_id, username) VALUES ('v', 'd', 'bea')"))


def test_server_upgrades_when_it_starts(engine, monkeypatch):
    old_database(engine, monkeypatch, stamped=False)
    monkeypatch.setattr(db_session, "engine", engine)
    logger = logging.getLogger("uvicorn.error")
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
    assert_current(engine)
    assert not logger.disabled
