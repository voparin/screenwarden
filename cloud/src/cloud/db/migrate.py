import logging
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

MIGRATIONS = Path(__file__).parents[3] / "migrations"
INITIAL = "6d00c50941c3"
ATTEMPTS = 30
ADVISORY_LOCK = 7233692  # any number, the same in every server

logger = logging.getLogger("uvicorn.error")


def upgrade(engine: Engine):
    """Bring the database to the current schema. All or nothing on Postgres."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return _upgrade(engine)
        except OperationalError as error:  # a table is in use, or the database is waking up
            if attempt == ATTEMPTS:
                raise
            logger.warning("Database upgrade, attempt %d: %s", attempt, type(error.orig).__name__)
            time.sleep(1)


def _upgrade(engine: Engine):
    # Without the ini file, which would switch off the server's own logging
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Rather fail to start than block the version that is still running
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            # One server at a time
            connection.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": ADVISORY_LOCK})
        config.attributes["connection"] = connection
        tables = inspect(connection).get_table_names()
        if "families" in tables and "alembic_version" not in tables:
            # Created by create_tables() before there were migrations
            command.stamp(config, INITIAL)
        command.upgrade(config, "head")
