import pytest
from datetime import date, datetime
from screenwarden.daemon.apps import INCOMPLETE, Running
from screenwarden.daemon.db import Database


@pytest.fixture
def db():
    d = Database(":memory:")
    d.init_schema()
    return d


def test_init_schema_creates_tables(db):
    conn = db._conn
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()}
    assert tables == {"sessions", "daily_usage", "time_grants", "app_usage", "unsynced_days"}


def test_record_session_start(db):
    db.record_session_start("jakob", datetime(2026, 8, 27, 9, 0, 0))
    row = db._conn.execute("SELECT user FROM sessions").fetchone()
    assert row[0] == "jakob"


def test_record_session_end(db):
    db.record_session_start("jakob", datetime(2026, 8, 27, 9, 0, 0))
    session_id = db._conn.execute("SELECT id FROM sessions").fetchone()[0]
    db.record_session_end(session_id, datetime(2026, 8, 27, 9, 30, 0))
    row = db._conn.execute("SELECT duration_seconds FROM sessions").fetchone()
    assert row[0] == 1800


def test_add_usage_seconds_upserts(db):
    db.add_usage_seconds("jakob", date(2026, 8, 27), 300)
    db.add_usage_seconds("jakob", date(2026, 8, 27), 300)
    row = db._conn.execute("SELECT total_seconds FROM daily_usage").fetchone()
    assert row[0] == 600


def test_get_usage_today_returns_zero_if_no_row(db):
    assert db.get_usage_today("jakob", date(2026, 8, 27)) == 0


def test_get_usage_today_returns_accumulated(db):
    db.add_usage_seconds("jakob", date(2026, 8, 27), 500)
    assert db.get_usage_today("jakob", date(2026, 8, 27)) == 500


def test_add_time_grant(db):
    db.add_time_grant("jakob", datetime(2026, 8, 27, 15, 0, 0), 600, "homework done")
    row = db._conn.execute("SELECT extra_seconds, reason FROM time_grants").fetchone()
    assert (row["extra_seconds"], row["reason"]) == (600, "homework done")


def test_get_pending_grants_returns_unprocessed(db):
    db.add_time_grant("jakob", datetime(2026, 8, 27, 15, 0, 0), 600, None)
    grants = db.get_pending_grants("jakob")
    assert len(grants) == 1
    assert grants[0]["extra_seconds"] == 600


def test_mark_grant_processed(db):
    db.add_time_grant("jakob", datetime(2026, 8, 27, 15, 0, 0), 600, None)
    grant_id = db._conn.execute("SELECT id FROM time_grants").fetchone()[0]
    db.mark_grant_processed(grant_id)
    grants = db.get_pending_grants("jakob")
    assert grants == []


def test_get_usage_last_30_days(db):
    db.add_usage_seconds("jakob", date(2026, 8, 27), 3600)
    db.add_usage_seconds("jakob", date(2026, 8, 26), 1800)
    rows = db.get_usage_last_30_days("jakob", reference_date=date(2026, 8, 27))
    assert len(rows) == 2
    assert rows[0]["date"] == "2026-08-27"
    assert rows[0]["total_seconds"] == 3600


def test_apps_are_added_up_and_forgotten(db):
    day = date(2027, 1, 2)
    db.add_app_seconds("alex", day, Running({"Firefox"}, {"Paint"}), 30, "p")
    db.add_app_seconds("alex", day, Running({"Firefox"}), 30, "p")
    db.add_app_seconds("bea", day, Running({"Chess"}), 30, "p")
    assert db.get_apps("alex", day, "p") == [{"name": "Firefox", "seconds": 60}, {"name": "Paint", "seconds": 30}]
    assert db.get_apps("alex", day, "another family") == []
    db.forget_old_apps(date(2027, 2, 1))
    assert len(db.get_apps("alex", day, "p")) == 2
    db.forget_old_apps(date(2027, 2, 2))
    assert db.get_apps("alex", day, "p") == []


def test_made_up_names_do_not_fill_the_list(db):
    day = date(2027, 1, 2)
    db.add_app_seconds("alex", day, Running({f"Menu {i}" for i in range(20)}), 30, "p")
    for n in range(2):
        db.add_app_seconds("alex", day, Running(own={f"{n}-{i}" for i in range(20)}), 30, "p")
    assert len(db.get_apps("alex", day, "p")) == 60, "apps in the menu do not use up the places"
    for n in range(100):
        db.add_app_seconds("alex", day, Running(own={f"A{n}-{i}" for i in range(20)}), 30, "p")
    db.add_app_seconds("alex", day, Running({"Firefox"}), 30, "p")
    names = [app["name"] for app in db.get_apps("alex", day, "p")]
    assert len(names) == 72 and "Firefox" in names and INCOMPLETE in names


def test_unsynced_days(db):
    today = date(2027, 1, 3)
    for day in (today, date(2027, 1, 2), date(2027, 1, 1), date(2027, 1, 1)):
        db.mark_unsynced(day, "p")
    assert db.unsynced_day_before(today, "p") == date(2027, 1, 1)
    assert db.unsynced_day_before(today, "another family") is None
    db.mark_synced(date(2027, 1, 1), "p")
    db.mark_synced(date(2027, 1, 2), "p")
    assert db.unsynced_day_before(today, "p") is None


def test_time_counts_on_while_the_disk_is_full(tmp_path):
    path, day = str(tmp_path / "usage.db"), date(2027, 1, 2)
    db = Database(path)
    db.init_schema()
    db.add_usage_seconds("alex", day, 30)
    db._conn.execute("PRAGMA query_only = 1")
    db.add_usage_seconds("alex", day, 30)
    db.add_usage_seconds("alex", day, 30)
    assert db.get_usage_today("alex", day) == 90
    db._conn.execute("PRAGMA query_only = 0")
    db.add_usage_seconds("bea", day, 30)
    assert db.get_usage_today("alex", day) == 90
    db.close()
    db = Database(path)
    assert (db.get_usage_today("alex", day), db.get_usage_today("bea", day)) == (90, 30)
    db.close()


def test_extra_time_counts_while_the_disk_is_full(tmp_path):
    path, now = str(tmp_path / "usage.db"), datetime(2027, 1, 2, 12)
    db = Database(path)
    db.init_schema()
    db._conn.execute("PRAGMA query_only = 1")
    db.add_time_grant("alex", now, 1800, None)
    db.add_usage_seconds("alex", now.date(), 30)
    assert db.get_granted_seconds("alex", now.date()) == 1800
    assert db.get_granted_seconds("alex", date(2027, 1, 3)) == db.get_granted_seconds("bea", now.date()) == 0
    db._conn.execute("PRAGMA query_only = 0")
    db.save()
    db.save()
    db.close()
    db = Database(path)
    assert db.get_granted_seconds("alex", now.date()) == 1800
    assert db.get_usage_today("alex", now.date()) == 30
    db.close()


def test_a_huge_grant_does_not_stop_the_clock(tmp_path):
    db, now = Database(str(tmp_path / "usage.db")), datetime(2027, 1, 2, 12)
    db.init_schema()
    db.add_time_grant("alex", now, 10 ** 30, None)
    db.add_usage_seconds("alex", now.date(), 30)
    assert db.saved
    assert (db.get_granted_seconds("alex", now.date()), db.get_usage_today("alex", now.date())) == (86400, 30)
    db.close()
