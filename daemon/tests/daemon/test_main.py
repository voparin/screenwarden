import json
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest

import screenwarden.daemon.main as daemon_main
from screenwarden.daemon.cloud_sync import SyncResult
from screenwarden.daemon.config import UserConfig
from screenwarden.daemon.tracker import Tracker, TrackerState

LIMITS = {"daily_limit_minutes": 30, "warning_minutes": 5, "grace_minutes": 5}


class StopLoop(BaseException):
    pass


class FakeTime:
    """Sleeping moves the clock; the daemon is stopped at `end`."""

    def __init__(self, end, on_sleep=lambda now: None):
        self.now, self.end, self.on_sleep = 0.0, end, on_sleep

    def sleep(self, seconds):
        self.now += seconds
        if self.now >= self.end:
            raise StopLoop
        self.on_sleep(self.now)

    def patch(self):
        return patch.multiple(daemon_main.time, sleep=self.sleep, monotonic=lambda: self.now)


@pytest.mark.parametrize("first_result", [
    SyncResult(ok=True, config={"jakob": LIMITS}),
    SyncResult(commands=[{"type": "config_change", "username": "jakob", "payload": LIMITS}]),
])
def test_cloud_limit_is_enforced_and_survives_config_reload(tmp_path, first_result):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 120, warning_minutes: 5, grace_minutes: 5}}\n"
    )
    limits = []

    class RecordingTracker(Tracker):
        def tick(self, **kwargs):
            limits.append(self._config.daily_limit_minutes)
            super().tick(**kwargs)

    # Only the first sync answers; later ones behave as if the cloud were offline.
    results = [first_result, SyncResult(), SyncResult()]
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "run" / "status.json")),
        patch.object(daemon_main, "Tracker", RecordingTracker),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=90).patch(),
        patch.object(daemon_main.SessionDetector, "is_active", return_value=False),
        patch.object(daemon_main.CloudSync, "sync", side_effect=results),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()

    assert limits == [120, 30, 30]
    status_path = tmp_path / "run" / "status.json"
    status = json.loads(status_path.read_text())
    assert status["users"]["jakob"]["daily_limit_minutes"] == 30
    assert bool(status["cloud_ok_at"]) == first_result.ok
    assert status_path.stat().st_mode & 0o777 == 0o600


def test_dashboard_can_be_off(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("dashboard: {enabled: false}\nusers: {}\n")
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main.uvicorn, "run") as run,
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=30).patch(),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    run.assert_not_called()


def test_locks_again_within_seconds_until_extra_time_is_granted(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "users: {jakob: {daily_limit_minutes: 1, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    db_path = str(tmp_path / "usage.db")
    locks = []

    def on_sleep(now):
        if now == 90:
            db = daemon_main.Database(db_path)
            db.add_time_grant("jakob", datetime.now(), 600, None)
            db.close()

    clock = FakeTime(end=150, on_sleep=on_sleep)
    with (
        patch.object(daemon_main, "DB_PATH", db_path),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        clock.patch(),
        # Nobody at the screen for a while
        patch.object(daemon_main.SessionDetector, "is_active", lambda self: not 45 < clock.now < 75),
        patch.object(daemon_main.Enforcer, "send_desktop_notification"),
        patch.object(daemon_main.Enforcer, "enforce_lock", lambda self, detector: locks.append(clock.now)),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()

    # One minute is used up at the second tick, at 30 s; the grant counts from 90 s
    assert sorted(set(locks)) == [30, 33, 36, 39, 42, 45, 75, 78, 81, 84, 87, 90]


@pytest.mark.parametrize("state, limits, text", [
    (TrackerState.WARNING, (60, 10, 5),
     "Your screen time for today runs out in 10 minutes. The screen locks 5 minutes after that."),
    (TrackerState.WARNING, (60, 1, 0), "Your screen time for today runs out in 1 minute. The screen locks then."),
    (TrackerState.GRACE, (60, 5, 2), "Your screen will lock in 2 minutes. Save your work."),
])
def test_notifications_say_the_configured_times(state, limits, text):
    enforcer = MagicMock()
    daemon_main._handle_state_change(state, TrackerState.OK, enforcer, UserConfig(*limits))
    assert enforcer.send_desktop_notification.call_args.args[1] == text
