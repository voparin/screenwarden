from unittest.mock import patch

import pytest

import screenwarden.daemon.main as daemon_main
from screenwarden.daemon.cloud_sync import SyncResult
from screenwarden.daemon.tracker import Tracker

LIMITS = {"daily_limit_minutes": 30, "warning_minutes": 5, "grace_minutes": 5}


class StopLoop(BaseException):
    pass


@pytest.mark.parametrize("first_result", [
    SyncResult(config={"jakob": LIMITS}),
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
