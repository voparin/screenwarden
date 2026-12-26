import grp
import json
import logging
import os
import pwd
import signal
import threading
import time
from datetime import datetime, date
from pathlib import Path

import uvicorn

from screenwarden.api.app import create_app
from screenwarden.daemon.cloud_sync import CloudSync
from screenwarden.daemon.config import Config, UserConfig
from screenwarden.daemon.db import Database
from screenwarden.daemon.session import SessionDetector
from screenwarden.daemon.enforcer import Enforcer
from screenwarden.daemon.tracker import Tracker, TrackerState

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DB_PATH = "/var/lib/screenwarden/usage.db"
CONFIG_PATH = "/etc/screenwarden/config.yaml"
STATUS_PATH = "/run/screenwarden/status.json"
TRAY_DIR = "/run/screenwarden/users"
TICK_SECONDS = 30
# How soon the screen locks again after the child unlocks it with their password
RELOCK_SECONDS = 3


def run():
    try:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        db = Database(DB_PATH)
        db.init_schema()
    except Exception:
        logger.exception("Failed to initialize database — failing safe (no time granted)")
        raise SystemExit(1)

    config = Config(CONFIG_PATH)
    config.load()

    # Start the parent dashboard API in a background thread
    if config.dashboard.enabled:
        api_app = create_app(db=db, config=config, password_hash=config.dashboard.password_hash)
        api_thread = threading.Thread(
            target=uvicorn.run,
            args=(api_app,),
            kwargs={"host": "0.0.0.0", "port": config.dashboard.port, "log_level": "warning"},
            daemon=True,
        )
        api_thread.start()
        logger.info("Dashboard started on port %d", config.dashboard.port)
    else:
        logger.info("Dashboard is turned off")

    cloud: CloudSync | None = (
        CloudSync(config.cloud.api_url, config.cloud.device_token)
        if config.cloud.device_token
        else None
    )
    if cloud:
        logger.info("Cloud sync enabled — %s", config.cloud.api_url)
    else:
        logger.info("Cloud sync disabled — no device_token configured")

    trackers: dict[str, Tracker] = {}
    detectors: dict[str, SessionDetector] = {}
    enforcers: dict[str, Enforcer] = {}

    # Limits set from the cloud. They win over the config file, which is
    # re-read on every tick, and last until the daemon restarts.
    cloud_users: dict[str, UserConfig] = {}

    def rebuild_trackers():
        for username, user_cfg in cloud_users.items():
            if username in config.users:
                config.users[username] = user_cfg
        for username, user_cfg in config.users.items():
            if username not in trackers:
                trackers[username] = Tracker(username, db, user_cfg)
                detectors[username] = SessionDetector(username)
                enforcers[username] = Enforcer(username)
            else:
                trackers[username]._config = user_cfg

    rebuild_trackers()

    def enforce_locks():
        # Again and again, not just when time runs out: the child can unlock
        # the screen with their own password.
        for username, tracker in trackers.items():
            if tracker.state == TrackerState.LOCKED and detectors[username].is_active():
                enforcers[username].enforce_lock(detectors[username])
            else:
                enforcers[username].lock_not_needed()

    running = True
    cloud_ok_at: float | None = None

    def handle_signal(signum, frame):
        nonlocal running
        logger.info("Received signal %d, shutting down", signum)
        running = False

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    logger.info("screenwarden daemon started")

    while running:
        tick_started = time.monotonic()
        try:
            config.load()
            rebuild_trackers()

            now = datetime.now()
            today = date.today()

            for username, tracker in trackers.items():
                detector = detectors[username]
                enforcer = enforcers[username]
                active = detector.is_active()
                prev_state = tracker.state
                tracker.tick(active=active, now=now, today=today)

                if tracker.state != prev_state:
                    _handle_state_change(tracker.state, prev_state, enforcer, tracker._config)

            enforce_locks()

            # Cloud sync — runs after local enforcement, never disrupts it
            if cloud:
                try:
                    result = cloud.sync(
                        users={u: db.get_usage_today(u, today) for u in trackers},
                        today=today,
                    )
                    if result.ok:
                        cloud_ok_at = time.time()
                    for cmd in result.commands:
                        if cmd["type"] == "grant" and cmd["username"] in trackers:
                            db.add_time_grant(
                                cmd["username"],
                                datetime.now(),
                                cmd["payload"]["extra_seconds"],
                                None,
                            )
                            logger.info(
                                "Cloud grant applied: +%ds for %s",
                                cmd["payload"]["extra_seconds"],
                                cmd["username"],
                            )
                        elif cmd["type"] == "config_change" and cmd["username"] in config.users:
                            payload = cmd["payload"]
                            new_cfg = UserConfig(
                                daily_limit_minutes=payload["daily_limit_minutes"],
                                warning_minutes=payload["warning_minutes"],
                                grace_minutes=payload["grace_minutes"],
                            )
                            cloud_users[cmd["username"]] = new_cfg
                            config.users[cmd["username"]] = new_cfg
                            trackers[cmd["username"]]._config = new_cfg
                            logger.info("Cloud config update applied for %s", cmd["username"])
                    for username, cfg in result.config.items():
                        if username in config.users:
                            new_cfg = UserConfig(**cfg)
                            cloud_users[username] = new_cfg
                            if new_cfg != config.users[username]:
                                config.users[username] = new_cfg
                                trackers[username]._config = new_cfg
                except Exception:
                    logger.exception("Unexpected error in cloud sync — continuing with local config")

            _write_status(trackers, db, today, cloud_ok_at)
            _write_tray_statuses(trackers, db, today, config.cloud.api_url if cloud else None)

        except Exception:
            logger.exception("Unhandled error in daemon loop")

        # A tick counts as TICK_SECONDS of use, so the work above is part of it
        next_tick = tick_started + TICK_SECONDS
        while running and (left := next_tick - time.monotonic()) > 0:
            locked = any(t.state == TrackerState.LOCKED for t in trackers.values())
            time.sleep(min(left, RELOCK_SECONDS) if locked else left)
            if locked:
                try:
                    enforce_locks()
                except Exception:
                    logger.exception("Could not enforce the lock")

    db.close()
    logger.info("screenwarden daemon stopped")


def _write_status(trackers: dict[str, Tracker], db: Database, today: date, cloud_ok_at: float | None):
    """What the installer reads to tell whether everything works. Root only."""
    status = {
        "updated_at": time.time(),
        "cloud_ok_at": cloud_ok_at,
        "users": {
            username: {
                "state": tracker.state.name,
                "used_seconds": db.get_usage_today(username, today),
                "daily_limit_minutes": tracker._config.daily_limit_minutes,
            }
            for username, tracker in trackers.items()
        },
    }
    path = Path(STATUS_PATH)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(f"{path}.new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(status, f)
        os.replace(f"{path}.new", path)
    except OSError as e:
        logger.warning("Could not write %s: %s", path, e)


def _admin_gid() -> int:
    for name in ("sudo", "wheel"):
        try:
            return grp.getgrnam(name).gr_gid
        except KeyError:
            continue
    return 0


def _write_tray_statuses(trackers: dict[str, Tracker], db: Database, today: date, parent_page: str | None):
    """One file per child for the tray icon, readable by that child and by admins only."""
    directory = Path(TRAY_DIR)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for old in directory.iterdir():
            if old.stem not in trackers:
                old.unlink()
    except OSError as e:
        logger.warning("Could not prepare %s: %s", directory, e)
        return
    for username, tracker in trackers.items():
        used = db.get_usage_today(username, today)
        limit = tracker._config.daily_limit_seconds + db.get_granted_seconds(username, today)
        status = {
            "updated_at": time.time(),
            "state": tracker.state.name,
            "used_seconds": used,
            "remaining_seconds": max(0, limit - used),
            "until_lock_seconds": max(0, limit + tracker._config.grace_seconds - used),
            "parent_page": parent_page,
        }
        path = directory / f"{username}.json"
        new = directory / f"{username}.new"
        try:
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(status, f)
            os.chown(new, pwd.getpwnam(username).pw_uid, _admin_gid())
            os.chmod(new, 0o440)
            os.replace(new, path)
        except (OSError, KeyError) as e:
            logger.warning("Could not write %s: %s", path, e)


def _minutes(count: int) -> str:
    return "1 minute" if count == 1 else f"{count} minutes"


def _handle_state_change(
    new_state: TrackerState,
    prev_state: TrackerState,
    enforcer: Enforcer,
    config: UserConfig,
):
    grace = _minutes(config.grace_minutes)
    if new_state == TrackerState.WARNING:
        enforcer.send_desktop_notification(
            "Screen time warning",
            f"Your screen time for today runs out in {_minutes(config.warning_minutes)}. "
            f"The screen locks {f'{grace} after that' if config.grace_minutes else 'then'}.",
        )
    elif new_state == TrackerState.GRACE:
        enforcer.send_desktop_notification(
            "Screen time limit reached",
            f"Your screen will lock in {grace}. Save your work.",
        )
    elif new_state == TrackerState.OK and prev_state in (TrackerState.WARNING, TrackerState.GRACE):
        enforcer.send_desktop_notification(
            "Extra time granted",
            "Your screen time has been extended.",
        )


def main():
    run()
