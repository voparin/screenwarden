from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

MIGRATIONS = Path(__file__).parents[3] / "migrations"
INITIAL = "6d00c50941c3"


def upgrade(engine: Engine):
    """Bring the database to the current schema. All or nothing on Postgres."""
    # Without the ini file, which would switch off the server's own logging
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Rather fail to start than block the version that is still running
            connection.execute(text("SET LOCAL lock_timeout = '15s'"))
        config.attributes["connection"] = connection
        tables = inspect(connection).get_table_names()
        if "families" in tables and "alembic_version" not in tables:
            # Created by create_tables() before there were migrations
            command.stamp(config, INITIAL)
        command.upgrade(config, "head")
