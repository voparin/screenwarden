import json
from datetime import datetime
from unittest.mock import patch

import pytest

import screenwarden.daemon.main as daemon_main
from screenwarden.daemon.cloud_sync import SyncResult
from screenwarden.daemon.tracker import Tracker

LIMITS = {"daily_limit_minutes": 30, "warning_minutes": 5, "grace_minutes": 5}


@pytest.fixture(autouse=True)
def tray_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_main, "TRAY_DIR", str(tmp_path / "tray"))
    return tmp_path / "tray"


class StopLoop(BaseException):
    pass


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
        patch.object(daemon_main.time, "sleep", side_effect=[None, None, StopLoop]),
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
        patch.object(daemon_main.time, "sleep", side_effect=StopLoop),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    run.assert_not_called()


def test_locks_again_every_tick_until_extra_time_is_granted(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "users: {jakob: {daily_limit_minutes: 1, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    db_path = str(tmp_path / "usage.db")
    locks_per_tick = []
    sessions = {"ids": ["2"]}

    def end_of_tick(_):
        locks_per_tick.append(lock.call_count)
        lock.reset_mock()
        tick = len(locks_per_tick)
        sessions["ids"] = [] if tick == 4 else ["2"]  # logged out for one tick
        if tick == 5:
            db = daemon_main.Database(db_path)
            db.add_time_grant("jakob", datetime.now(), 600, None)
            db.close()
        if tick == 6:
            raise StopLoop

    with (
        patch.object(daemon_main, "DB_PATH", db_path),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        patch.object(daemon_main.time, "sleep", side_effect=end_of_tick),
        patch.object(daemon_main.SessionDetector, "get_session_ids", lambda self: sessions["ids"]),
        patch.object(daemon_main.SessionDetector, "is_active", lambda self: bool(sessions["ids"])),
        patch.object(daemon_main.Enforcer, "send_desktop_notification"),
        patch.object(daemon_main.Enforcer, "lock_sessions") as lock,
        pytest.raises(StopLoop),
    ):
        daemon_main.run()

    assert locks_per_tick == [0, 1, 1, 1, 0, 0]


def test_tray_file_is_only_for_the_child_and_admins(tmp_path, tray_dir, monkeypatch):
    tray_dir.mkdir()
    (tray_dir / "former.json").write_text("{}")
    db = daemon_main.Database(str(tmp_path / "usage.db"))
    db.init_schema()
    today = datetime.now().date()
    tracker = Tracker("alex", db, daemon_main.UserConfig(60, 5, 5))
    db.add_usage_seconds("alex", today, 600)
    owners = []
    monkeypatch.setattr(daemon_main.pwd, "getpwnam", lambda name: type("U", (), {"pw_uid": 1001}))
    monkeypatch.setattr(daemon_main, "_admin_gid", lambda: 27)
    monkeypatch.setattr(daemon_main.os, "chown", lambda path, uid, gid: owners.append((uid, gid)))

    daemon_main._write_tray_statuses({"alex": tracker}, db, today, "https://parents")

    assert [p.name for p in tray_dir.iterdir()] == ["alex.json"]
    assert owners == [(1001, 27)]
    assert (tray_dir / "alex.json").stat().st_mode & 0o777 == 0o440
    status = json.loads((tray_dir / "alex.json").read_text())
    assert status["remaining_seconds"] == 3000
    assert status["until_lock_seconds"] == 3300
    db.close()
