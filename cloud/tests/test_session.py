import os
import subprocess
import sys


def test_postgres_url_works_with_installed_driver():
    # DATABASE_URL has no explicit driver in production, so SQLAlchemy's default
    # Postgres driver must be one we install. Creating the engine imports it.
    env = {**os.environ, "DATABASE_URL": "postgresql://user:pass@localhost/db"}
    result = subprocess.run(
        [sys.executable, "-c", "import cloud.db.session"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
