import os

import pytest
from sqlalchemy import text

from cloud.db.session import connect

POSTGRES = os.getenv("TEST_POSTGRES_URL")


@pytest.mark.skipif(not POSTGRES, reason="CI only")
def test_survives_connections_dropped_by_the_database():
    engine, other = connect(POSTGRES), connect(POSTGRES)
    try:
        with engine.connect() as connection:
            pid = connection.execute(text("SELECT pg_backend_pid()")).scalar()
        with other.connect() as connection:
            assert connection.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}).scalar()
        with engine.connect() as connection:
            assert connection.execute(text("SELECT pg_backend_pid()")).scalar() != pid
    finally:
        engine.dispose()
        other.dispose()
