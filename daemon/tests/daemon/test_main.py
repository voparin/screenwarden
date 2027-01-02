import json
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import pytest

import screenwarden.daemon.main as daemon_main
from screenwarden.daemon.apps import Running
from screenwarden.daemon.cloud_sync import SyncResult
from screenwarden.daemon.config import UserConfig
from screenwarden.daemon.tracker import Tracker, TrackerState

LIMITS = {"daily_limit_minutes": 30, "warning_minutes": 5, "grace_minutes": 5}


@pytest.fixture(autouse=True)
def tray_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_main, "TRAY_DIR", str(tmp_path / "tray"))
    monkeypatch.setattr(daemon_main, "CLOUD_LIMITS_PATH", str(tmp_path / "cloud-limits.json"))
    return tmp_path / "tray"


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

    # One minute is used up at the second tick, at 30 s; the grant comes at 90 s
    assert sorted(set(locks)) == list(range(30, 90, 3))


@pytest.mark.parametrize("limits, used_minutes, text", [
    ((60, 10, 5), 50, "Your screen time for today runs out in 10 minutes. The screen locks 5 minutes after that."),
    ((60, 1, 0), 59, "Your screen time for today runs out in 1 minute. The screen locks then."),
    ((60, 5, 2), 60, "Your screen will lock in 2 minutes. Save your work."),
    # The daemon was restarted, or the limit lowered, in the middle of it
    ((60, 5, 5), 64, "Your screen will lock in 1 minute. Save your work."),
])
def test_notifications_say_the_time_really_left(tmp_path, limits, used_minutes, text):
    db = daemon_main.Database(str(tmp_path / "usage.db"))
    db.init_schema()
    today = datetime.now().date()
    db.add_usage_seconds("alex", today, used_minutes * 60)
    tracker = Tracker("alex", db, UserConfig(*limits))
    tracker.refresh(today)
    enforcer = MagicMock()
    daemon_main._handle_state_change(tracker.state, TrackerState.OK, enforcer, tracker)
    assert enforcer.send_desktop_notification.call_args.args[1] == text
    db.close()


def test_tray_files_belong_to_root_and_only_groups_can_read(tmp_path, tray_dir, monkeypatch):
    tray_dir.mkdir()
    (tray_dir / "former.json").write_text("{}")
    db = daemon_main.Database(str(tmp_path / "usage.db"))
    db.init_schema()
    today = datetime.now().date()
    tracker = Tracker("alex", db, UserConfig(60, 5, 5))
    db.add_usage_seconds("alex", today, 600)
    owners = []
    monkeypatch.setattr(daemon_main.pwd, "getpwnam", lambda name: type("U", (), {"pw_gid": 1001}))
    monkeypatch.setattr(daemon_main.grp, "getgrgid", lambda gid: type("G", (), {"gr_name": "alex"}))
    monkeypatch.setattr(daemon_main, "_admin_gid", lambda: 27)
    monkeypatch.setattr(daemon_main.os, "fchown", lambda fd, uid, gid: owners.append((uid, gid)))

    daemon_main._write_tray_statuses({"alex": tracker}, db, today, "https://parents", newer_version="99.0")

    child, admin = tray_dir / "alex.json", tray_dir / "admin" / "alex.json"
    assert sorted(tray_dir.rglob("*.json")) == [admin, child]
    assert owners == [(-1, 1001), (-1, 27)]
    assert {p.stat().st_mode & 0o777 for p in (child, admin)} == {0o640}
    status = json.loads(child.read_text())
    assert status["remaining_seconds"] == 3000
    assert status["until_lock_seconds"] == 3300
    assert status["version"] == daemon_main.VERSION
    assert "parent_page" not in status and "newer_version" not in status
    assert json.loads(admin.read_text())["parent_page"] == "https://parents"
    assert json.loads(admin.read_text())["newer_version"] == "99.0"
    daemon_main._write_tray_statuses({"alex": tracker}, db, today, "https://parents",
                                     newer_version=daemon_main.VERSION)
    assert json.loads(admin.read_text())["newer_version"] is None
    db.close()


def test_cloud_limit_survives_a_restart_without_network(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 120, warning_minutes: 5, grace_minutes: 5}}\n"
    )

    def run_once(result):
        with (
            patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
            patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
            patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
            patch.object(daemon_main.uvicorn, "run"),
            patch.object(daemon_main.signal, "signal"),
            FakeTime(end=30).patch(),
            patch.object(daemon_main.SessionDetector, "is_active", return_value=False),
            patch.object(daemon_main.CloudSync, "sync", return_value=result),
            pytest.raises(StopLoop),
        ):
            daemon_main.run()
        return json.loads((tmp_path / "status.json").read_text())["users"]["jakob"]["daily_limit_minutes"]

    assert run_once(SyncResult(ok=True, config={"jakob": LIMITS})) == 30
    assert run_once(SyncResult()) == 30
    # Disconnected by the parent: the limits set on this computer count again
    run_once(SyncResult(revoked=True))
    assert run_once(SyncResult()) == 120


def test_a_failed_save_of_the_limits_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon_main, "CLOUD_LIMITS_PATH", str(tmp_path / "missing" / "limits.json"))
    assert daemon_main._save_cloud_limits({"alex": UserConfig(30, 5, 5)}) is False


def test_extra_time_from_the_cloud_counts_at_once(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 1, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    grant = SyncResult(ok=True, commands=[
        {"type": "grant", "username": "jakob", "payload": {"extra_seconds": 600}}])
    locks = []
    clock = FakeTime(end=85)
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        clock.patch(),
        patch.object(daemon_main.SessionDetector, "is_active", return_value=True),
        patch.object(daemon_main.CloudSync, "sync", side_effect=[SyncResult(), SyncResult(), grant]),
        patch.object(daemon_main.Enforcer, "send_desktop_notification"),
        patch.object(daemon_main.Enforcer, "enforce_lock", lambda self, detector: locks.append(clock.now)),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    # Time is up at 30 s, the grant arrives with the sync at 60 s
    assert max(locks) == 60


@pytest.mark.parametrize("group, gid", [("alex", 100), ("users", 0)])
def test_a_shared_group_never_gets_to_read(monkeypatch, group, gid):
    monkeypatch.setattr(daemon_main.pwd, "getpwnam", lambda name: type("U", (), {"pw_gid": 100}))
    monkeypatch.setattr(daemon_main.grp, "getgrgid", lambda _: type("G", (), {"gr_name": group}))
    assert daemon_main._private_gid("alex") == gid


@pytest.mark.parametrize("broken", [False, True])
def test_apps_go_to_the_cloud_and_never_stop_the_limit(tmp_path, tray_dir, broken):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 1, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    sent, locks = [], []

    def sync(self, apps, **kwargs):
        sent.append(apps["jakob"])
        return SyncResult(ok=not broken, revoked=broken)

    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        patch.object(daemon_main, "_private_gid", return_value=-1),
        patch.object(daemon_main, "_admin_gid", return_value=-1),
        patch.object(daemon_main, "running_apps",
                     side_effect=RuntimeError if broken else None, return_value=Running({"Firefox"})),
        patch.object(daemon_main.Database, "forget_old_apps", side_effect=OSError if broken else None),
        FakeTime(end=60).patch(),
        patch.object(daemon_main.SessionDetector, "is_active", return_value=True),
        patch.object(daemon_main.Enforcer, "send_desktop_notification"),
        patch.object(daemon_main.Enforcer, "enforce_lock", lambda self, detector: locks.append(1)),
        patch.object(daemon_main.CloudSync, "sync", sync),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    assert locks
    assert (tmp_path / "usage.db").stat().st_mode & 0o777 == 0o600
    assert sent == ([[], []] if broken else [[{"name": "Firefox", "seconds": s}] for s in (30, 60)])
    status = json.loads((tmp_path / "status.json").read_text())
    assert bool(status["cloud_ok_at"]) != broken
    # Disconnected, nobody sees them, and the child is not told otherwise
    assert json.loads((tray_dir / "jakob.json").read_text()).get("apps") == (None if broken else sent[-1])
    assert "apps" not in json.loads((tray_dir / "admin" / "jakob.json").read_text())


def test_days_spent_offline_are_sent_later(tmp_path):
    from datetime import timedelta
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 60, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    today = datetime.now().date()
    old = [today - timedelta(days=n) for n in (2, 1)]
    pairing = daemon_main.hashlib.sha256(b"token").hexdigest()[:16]
    db = daemon_main.Database(str(tmp_path / "usage.db"))
    db.init_schema()
    for n, day in enumerate(old):
        db.add_usage_seconds("jakob", day, 100 + n)
        db.add_app_seconds("jakob", day, Running({f"App {n}"}), 100 + n, pairing)
        db.mark_unsynced(day, pairing)
    db.close()
    sent = []

    def sync(self, users, today, apps, **kwargs):
        sent.append((today, users["jakob"], [a["name"] for a in apps["jakob"]]))
        return SyncResult(ok=len(sent) != 2)  # the second one fails

    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=150).patch(),
        patch.object(daemon_main.SessionDetector, "is_active", return_value=False),
        patch.object(daemon_main.CloudSync, "sync", sync),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    first, second = (old[0], 100, ["App 0"]), (old[1], 101, ["App 1"])
    now = (today, 0, [])
    assert sent == [first, now, now, second, now]


def test_unreadable_apps_hold_nothing_up():
    db = MagicMock()
    db.get_apps.side_effect = db.unsynced_day_before.side_effect = OSError
    assert daemon_main._apps(db, "jakob", None, "p") is None and daemon_main._unsynced_day(db, None, "p") is None


@pytest.mark.parametrize("cloud, now, cleaned", [
    (True, datetime(2027, 1, 2, 12), date(2027, 1, 2)),
    (True, None, None),
    (False, None, date.today()),
])
def test_old_apps_go_by_the_servers_clock(tmp_path, cloud, now, cleaned):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(("cloud: {device_token: token}\n" if cloud else "") + "users: {}\n")
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=90).patch(),
        patch.object(daemon_main.CloudSync, "sync", return_value=SyncResult(now=now)),
        patch.object(daemon_main.Database, "forget_old_apps") as forget,
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    assert [call.args[0] for call in forget.call_args_list] == ([cleaned] if cleaned else [])


def test_a_day_is_only_done_if_its_apps_were_sent(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "cloud: {device_token: token}\n"
        "users: {jakob: {daily_limit_minutes: 60, warning_minutes: 0, grace_minutes: 0}}\n"
    )
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=700).patch(),
        patch.object(daemon_main.SessionDetector, "is_active", return_value=False),
        patch.object(daemon_main.CloudSync, "sync", return_value=SyncResult(ok=True)) as sync,
        patch.object(daemon_main.Updates, "works") as works,
        # Read for the cloud and for the tray icon in each round
        patch.object(daemon_main.Database, "get_apps", side_effect=[OSError, OSError] + [[]] * 100),
        patch.object(daemon_main.Database, "mark_synced") as done,
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    assert done.call_count == sync.call_count - 1
    assert 0 < works.call_count < 5


def test_an_old_day_that_stays_does_not_hold_up_today(tmp_path):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("cloud: {device_token: token}\nusers: {}\n")
    today, old = date.today(), date(2026, 12, 1)
    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=120).patch(),
        patch.object(daemon_main.CloudSync, "sync", return_value=SyncResult(ok=True)) as sync,
        patch.object(daemon_main.Database, "unsynced_day_before", return_value=old),
        patch.object(daemon_main.Database, "mark_synced", side_effect=OSError),
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    assert [call.kwargs["today"] for call in sync.call_args_list] == [old, today, old, today]


@pytest.mark.parametrize("full, broken, active, works", [
    (True, False, True, False), (True, False, False, False), (False, True, True, False), (False, False, True, True),
])
def test_the_lock_comes_even_with_a_full_disk_or_an_error(tmp_path, full, broken, active, works):
    config_path = tmp_path / "config.yaml"
    limits = "{daily_limit_minutes: 1, warning_minutes: 0, grace_minutes: 0}"
    config_path.write_text(f"users: {{bea: {limits}, jakob: {limits}}}\n")
    real_init = daemon_main.Database.init_schema

    def then_full(db):
        real_init(db)
        db._conn.execute(f"PRAGMA query_only = {int(full)}")

    def is_active(detector):
        if broken and detector._username == "bea":
            raise OSError("broken")
        return active

    with (
        patch.object(daemon_main, "DB_PATH", str(tmp_path / "usage.db")),
        patch.object(daemon_main, "STATUS_PATH", str(tmp_path / "status.json")),
        patch.object(daemon_main, "CONFIG_PATH", str(config_path)),
        patch.object(daemon_main.uvicorn, "run"),
        patch.object(daemon_main.signal, "signal"),
        FakeTime(end=90).patch(),
        patch.object(daemon_main.Database, "init_schema", then_full),
        patch.object(daemon_main.SessionDetector, "is_active", is_active),
        patch.object(daemon_main.Enforcer, "enforce_lock") as lock,
        pytest.raises(StopLoop),
    ):
        daemon_main.run()
    assert lock.called == active
    # If not, an update to this version is taken back
    assert json.loads((tmp_path / "status.json").read_text())["limits_work"] == works
