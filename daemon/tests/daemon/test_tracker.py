import pytest
from datetime import date, datetime
from unittest.mock import MagicMock, patch
from screenwarden.daemon.tracker import Tracker, TrackerState
from screenwarden.daemon.db import Database
from screenwarden.daemon.config import UserConfig


def make_db() -> Database:
    db = Database(":memory:")
    db.init_schema()
    return db


def make_config(limit_min=120, warn_min=5, grace_min=5) -> UserConfig:
    return UserConfig(
        daily_limit_minutes=limit_min,
        warning_minutes=warn_min,
        grace_minutes=grace_min,
    )


def test_initial_state_is_ok():
    tracker = Tracker("jakob", make_db(), make_config())
    assert tracker.state == TrackerState.OK


def test_tick_adds_seconds_when_session_active():
    db = make_db()
    tracker = Tracker("jakob", db, make_config())
    day = date(2026, 8, 27)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 30), today=day)
    # 30 seconds added (tick interval)
    assert db.get_usage_today("jakob", day) == 30


def test_tick_does_not_add_seconds_when_inactive():
    db = make_db()
    tracker = Tracker("jakob", db, make_config())
    day = date(2026, 8, 27)
    tracker.tick(active=False, now=datetime(2026, 8, 27, 10, 0, 30), today=day)
    assert db.get_usage_today("jakob", day) == 0


def test_state_becomes_warning_at_threshold():
    db = make_db()
    config = make_config(limit_min=10, warn_min=5, grace_min=2)
    tracker = Tracker("jakob", db, config)
    day = date(2026, 8, 27)
    # Add 5 minutes (300s) = at warning threshold (10min - 5min)
    db.add_usage_seconds("jakob", day, 300)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 30), today=day)
    assert tracker.state == TrackerState.WARNING


def test_state_becomes_grace_at_limit():
    db = make_db()
    config = make_config(limit_min=10, warn_min=5, grace_min=2)
    tracker = Tracker("jakob", db, config)
    day = date(2026, 8, 27)
    # Add 10 minutes (600s) = at limit
    db.add_usage_seconds("jakob", day, 600)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 30), today=day)
    assert tracker.state == TrackerState.GRACE


def test_grant_extends_effective_limit():
    db = make_db()
    config = make_config(limit_min=10, warn_min=5, grace_min=2)
    tracker = Tracker("jakob", db, config)
    day = date(2026, 8, 27)
    db.add_usage_seconds("jakob", day, 600)  # at limit
    db.add_time_grant("jakob", datetime(2026, 8, 27, 10, 0, 0), 600, None)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 30), today=day)
    # 10 min used + 10 min grant = 20 min effective limit, state should be OK
    assert tracker.state == TrackerState.OK


def test_grace_expires_transitions_to_locked():
    db = make_db()
    config = make_config(limit_min=1, warn_min=0, grace_min=1)
    tracker = Tracker("jakob", db, config)
    day = date(2026, 8, 27)
    db.add_usage_seconds("jakob", day, 60)  # at limit
    # First tick enters grace
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 0), today=day)
    assert tracker.state == TrackerState.GRACE
    # Add more seconds to exhaust grace
    db.add_usage_seconds("jakob", day, 60)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 1, 30), today=day)
    assert tracker.state == TrackerState.LOCKED


def test_grant_while_locked_unlocks():
    db = make_db()
    config = make_config(limit_min=1, warn_min=0, grace_min=0)
    tracker = Tracker("jakob", db, config)
    day = date(2026, 8, 27)
    db.add_usage_seconds("jakob", day, 60)
    tracker.tick(active=True, now=datetime(2026, 8, 27, 10, 0, 0), today=day)
    assert tracker.state == TrackerState.LOCKED
    # Grant extra time while locked
    db.add_time_grant("jakob", datetime(2026, 8, 27, 10, 1, 0), 600, None)
    tracker.tick(active=False, now=datetime(2026, 8, 27, 10, 1, 30), today=day)
    assert tracker.state == TrackerState.OK


def _ticks(tracker, day, count):
    states = []
    for _ in range(count):
        tracker.tick(active=True, now=datetime(day.year, day.month, day.day, 10), today=day)
        states.append(tracker.state)
    return states


def test_new_day_resets_lock_and_locks_again():
    tracker = Tracker("jakob", make_db(), make_config(limit_min=2, warn_min=1, grace_min=1))
    first = _ticks(tracker, date(2026, 8, 27), 8)
    second = _ticks(tracker, date(2026, 8, 28), 8)
    assert first[-1] == TrackerState.LOCKED
    assert second == first


def test_grant_does_not_carry_over_to_next_day():
    db = make_db()
    tracker = Tracker("jakob", db, make_config(limit_min=1, warn_min=0, grace_min=0))
    db.add_time_grant("jakob", datetime(2026, 8, 27, 10), 600, None)
    assert _ticks(tracker, date(2026, 8, 27), 3)[-1] == TrackerState.OK
    assert _ticks(tracker, date(2026, 8, 28), 3)[-1] == TrackerState.LOCKED


def test_grant_survives_daemon_restart():
    db = make_db()
    config = make_config(limit_min=1, warn_min=0, grace_min=0)
    day = date(2026, 8, 27)
    db.add_time_grant("jakob", datetime(2026, 8, 27, 10), 600, None)
    _ticks(Tracker("jakob", db, config), day, 1)
    assert _ticks(Tracker("jakob", db, config), day, 3)[-1] == TrackerState.OK


def test_raised_limit_unlocks():
    tracker = Tracker("jakob", make_db(), make_config(limit_min=1, warn_min=0, grace_min=0))
    day = date(2026, 8, 27)
    assert _ticks(tracker, day, 2)[-1] == TrackerState.LOCKED
    tracker._config = make_config(limit_min=60)
    assert _ticks(tracker, day, 1)[-1] == TrackerState.OK
