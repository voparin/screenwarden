import grp
import hashlib
import json
import logging
import os
import pwd
import signal
import threading
import time
from dataclasses import asdict
from datetime import datetime, date
from pathlib import Path

import uvicorn

from screenwarden.api.app import create_app
from screenwarden.daemon.apps import running_apps
from screenwarden.daemon.cloud_sync import CloudSync, SyncResult
from screenwarden.daemon.config import Config, UserConfig
from screenwarden.daemon.db import Database
from screenwarden.daemon.session import SessionDetector
from screenwarden.daemon.enforcer import Enforcer
from screenwarden.daemon.tracker import Tracker, TrackerState
from screenwarden.daemon.update import VERSION, Updates

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

DB_PATH = "/var/lib/screenwarden/usage.db"
CONFIG_PATH = "/etc/screenwarden/config.yaml"
STATUS_PATH = "/run/screenwarden/status.json"
TRAY_DIR = "/run/screenwarden/users"
CLOUD_LIMITS_PATH = "/var/lib/screenwarden/cloud-limits.json"
TICK_SECONDS = 30
# How soon the screen locks again after the child unlocks it with their password
RELOCK_SECONDS = 3
# After running and syncing this long, this version works
PROVEN_SECONDS = 600


def run():
    try:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        db = Database(DB_PATH)
        # One child must not see what the other one did
        os.chmod(DB_PATH, 0o600)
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
    # re-read on every tick, and are kept on disk: a restart without a network
    # must not bring the config file's limits back.
    cloud_users: dict[str, UserConfig] = _load_cloud_limits() if cloud else {}
    saved_cloud_users = dict(cloud_users)
    updates = Updates(config.cloud.api_url, config.cloud.device_token)
    pairing = hashlib.sha256((config.cloud.device_token or "").encode()).hexdigest()[:16]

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
            if tracker.state == TrackerState.LOCKED:
                enforcers[username].enforce_lock(detectors[username])
            else:
                enforcers[username].lock_not_needed()

    def refresh_states():
        # Extra time or a new limit counts at once, not from the next tick
        for username, tracker in trackers.items():
            try:
                prev_state = tracker.state
                tracker.refresh(date.today())
                if tracker.state != prev_state:
                    _handle_state_change(tracker.state, prev_state, enforcers[username], tracker)
            except Exception:
                logger.exception("Could not work out the time left of %s", username)

    running = True
    cloud_ok_at: float | None = None
    revoked = False
    newer_version: str | None = None
    synced = True
    sent_old = False
    cleaned_on: date | None = None
    started_at = time.monotonic()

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

            errors = False
            for username, tracker in trackers.items():
                active = False
                # Nothing that fails for one child may keep the lock from coming
                try:
                    active = detectors[username].is_active()
                    prev_state = tracker.state
                    tracker.tick(active=active, now=now, today=today)

                    if tracker.state != prev_state:
                        _handle_state_change(tracker.state, prev_state, enforcers[username], tracker)
                except Exception:
                    errors = True
                    logger.exception("Could not count the time of %s", username)
                # Kept only for the parent page
                if active and cloud and not revoked:
                    try:
                        db.mark_unsynced(today, pairing)
                        db.add_app_seconds(username, today, running_apps(username), TICK_SECONDS, pairing)
                    except Exception:
                        logger.exception("Could not record the apps of %s", username)

            enforce_locks()
            # Kept only in memory, a restart would give the time back
            limits_work = not errors and db.saved

            # Cloud sync — runs after local enforcement, never disrupts it
            if cloud:
                result = SyncResult()
                # One day at a time, and after an old one always today. So an old day that
                # cannot be sent, or not be noted as sent, holds nothing up.
                day = (synced and not sent_old and _unsynced_day(db, today, pairing)) or today
                sent_old = day != today
                synced = False
                apps = {u: _apps(db, u, day, pairing) for u in trackers}
                try:
                    result = cloud.sync(
                        users={u: db.get_usage_today(u, day) for u in trackers},
                        today=day,
                        version=updates.proven_version(),
                        update_failed=updates.failed(),
                        apps=apps,
                    )
                    if result.ok:
                        cloud_ok_at = time.time()
                        revoked = False
                        synced = True
                        newer_version = result.newer_version
                    if result.revoked:
                        revoked = True
                        # Back to the limits set on this computer
                        cloud_users.clear()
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

                if cloud_users != saved_cloud_users:
                    if _save_cloud_limits(cloud_users):
                        saved_cloud_users = dict(cloud_users)
                if synced:
                    try:
                        if None not in apps.values():
                            db.mark_synced(day, pairing)
                        if limits_work and time.monotonic() - started_at > PROVEN_SECONDS:
                            updates.works()
                    except Exception:
                        logger.exception("Could not note what was sent")
                refresh_states()
                try:
                    updates.handle_soon(result.update)
                except Exception:
                    logger.exception("Could not update")

            # By the server's clock, as a wrong one here would delete days not sent yet
            clean_day = today if not cloud else result.now.date() if result.now else None
            if clean_day and cleaned_on != clean_day:
                try:
                    db.forget_old_apps(clean_day)
                    cleaned_on = clean_day
                except Exception:
                    logger.exception("Could not delete old app lists")

            # The installer and the updater take it as proof that this version works
            if limits_work:
                _write_status(trackers, db, today, cloud_ok_at)
            _write_tray_statuses(trackers, db, today, config.cloud.api_url if cloud else None,
                                 pairing if cloud and not revoked else None, newer_version)

        except Exception:
            logger.exception("Unhandled error in daemon loop")

        # A tick counts as TICK_SECONDS of use, so the work above is part of it
        next_tick = tick_started + TICK_SECONDS
        while running and (left := next_tick - time.monotonic()) > 0:
            locked = any(t.state == TrackerState.LOCKED for t in trackers.values())
            time.sleep(min(left, RELOCK_SECONDS) if locked else left)
            if locked:
                try:
                    refresh_states()
                    enforce_locks()
                except Exception:
                    logger.exception("Could not enforce the lock")

    db.close()
    logger.info("screenwarden daemon stopped")


def _apps(db: Database, username: str, day: date, pairing: str) -> list[dict] | None:
    """None if they cannot be read: extra time and limits must still arrive."""
    try:
        return db.get_apps(username, day, pairing)
    except Exception:
        logger.exception("Could not read the apps of %s", username)
        return None


def _unsynced_day(db: Database, today: date, pairing: str) -> date | None:
    try:
        return db.unsynced_day_before(today, pairing)
    except Exception:
        logger.exception("Could not look up what was not sent")
        return None


def _write_status(trackers: dict[str, Tracker], db: Database, today: date, cloud_ok_at: float | None):
    """What the installer reads to tell whether everything works. Root only."""
    status = {
        "version": VERSION,
        "pid": os.getpid(),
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
        _write_json(path, status)
    except OSError as e:
        logger.warning("Could not write %s: %s", path, e)


def _load_cloud_limits() -> dict[str, UserConfig]:
    try:
        with open(CLOUD_LIMITS_PATH) as f:
            return {username: UserConfig(**limits) for username, limits in json.load(f).items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as e:
        logger.warning("Could not read %s: %s", CLOUD_LIMITS_PATH, e)
        return {}


def _save_cloud_limits(users: dict[str, UserConfig]) -> bool:
    try:
        _write_json(Path(CLOUD_LIMITS_PATH), {name: asdict(limits) for name, limits in users.items()})
    except OSError as e:
        logger.warning("Could not write %s: %s", CLOUD_LIMITS_PATH, e)
        return False
    return True


def _write_json(path: Path, data: dict, reader_gid: int | None = None):
    """Replaces the file in one step. Only root can write it; a group may read it."""
    new = path.with_name(path.name + ".new")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f)
        if reader_gid is not None:
            # The child must not own it: an owner can make a file writable
            os.fchown(f.fileno(), -1, reader_gid)
            os.fchmod(f.fileno(), 0o640)
    os.replace(new, path)


def _admin_gid() -> int:
    for name in ("sudo", "wheel"):
        try:
            return grp.getgrnam(name).gr_gid
        except KeyError:
            continue
    return 0


def _private_gid(username: str) -> int:
    """The user's own group, or root's where accounts share one: then no tray icon for the child."""
    user = pwd.getpwnam(username)
    return user.pw_gid if grp.getgrgid(user.pw_gid).gr_name == username else 0


def _write_tray_statuses(trackers: dict[str, Tracker], db: Database, today: date, parent_page: str | None,
                         pairing: str | None = None, newer_version: str | None = None):
    """What the tray icon shows: one file per child for them, one more for admins."""
    for_child = Path(TRAY_DIR)
    for_admins = for_child / "admin"
    try:
        for_admins.mkdir(parents=True, exist_ok=True)
        for directory in (for_child, for_admins):
            for old in directory.glob("*.json"):
                if old.stem not in trackers:
                    old.unlink()
    except OSError as e:
        logger.warning("Could not prepare %s: %s", for_child, e)
        return
    for username, tracker in trackers.items():
        used = db.get_usage_today(username, today)
        limit = tracker._config.daily_limit_seconds + db.get_granted_seconds(username, today)
        status = {
            "updated_at": time.time(),
            "version": VERSION,
            "state": tracker.state.name,
            "used_seconds": used,
            "remaining_seconds": max(0, limit - used),
            "until_lock_seconds": max(0, limit + tracker._config.grace_seconds - used),
        }
        try:
            # Nobody is watched in secret
            own = {**status, "apps": (_apps(db, username, today, pairing) or [])[:5]} if pairing else status
            _write_json(for_child / f"{username}.json", own, _private_gid(username))
            # Right after an update the server still goes by the version before it
            newer = newer_version if newer_version != VERSION else None
            for_admin = {**status, "parent_page": parent_page, "newer_version": newer}
            _write_json(for_admins / f"{username}.json", for_admin, _admin_gid())
        except (OSError, KeyError) as e:
            logger.warning("Could not write the tray status of %s: %s", username, e)


def _minutes(seconds: int) -> str:
    count = max(1, (seconds + 59) // 60)
    return "1 minute" if count == 1 else f"{count} minutes"


def _handle_state_change(
    new_state: TrackerState,
    prev_state: TrackerState,
    enforcer: Enforcer,
    tracker: Tracker,
):
    # What is really left, which is less than configured after a restart or a
    # lowered limit
    grace = tracker._config.grace_seconds
    if new_state == TrackerState.WARNING:
        enforcer.send_desktop_notification(
            "Screen time warning",
            f"Your screen time for today runs out in {_minutes(tracker.seconds_left)}. "
            f"The screen locks {f'{_minutes(grace)} after that' if grace else 'then'}.",
        )
    elif new_state == TrackerState.GRACE:
        enforcer.send_desktop_notification(
            "Screen time limit reached",
            f"Your screen will lock in {_minutes(tracker.seconds_left + grace)}. Save your work.",
        )
    elif new_state == TrackerState.OK and prev_state in (TrackerState.WARNING, TrackerState.GRACE):
        enforcer.send_desktop_notification(
            "Extra time granted",
            "Your screen time has been extended.",
        )


def main():
    run()
