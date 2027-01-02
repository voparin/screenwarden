import logging
import sqlite3
import threading
from datetime import date, datetime, timedelta
from typing import Optional

from screenwarden.daemon.apps import INCOMPLETE, Running

logger = logging.getLogger(__name__)

MAX_OWN_NAMES = 50
DAY_SECONDS = 24 * 3600


class Database:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        # Use that could not be written, by user and day
        self._unsaved: dict[tuple[str, str], int] = {}
        # Extra time that could not: user, when, seconds, reason
        self._unsaved_grants: list[tuple[str, str, int, str | None]] = []

    def init_schema(self):
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY,
                user TEXT NOT NULL,
                started_at DATETIME NOT NULL,
                ended_at DATETIME,
                duration_seconds INTEGER
            );
            CREATE TABLE IF NOT EXISTS daily_usage (
                id INTEGER PRIMARY KEY,
                user TEXT NOT NULL,
                date DATE NOT NULL,
                total_seconds INTEGER NOT NULL DEFAULT 0,
                UNIQUE(user, date)
            );
            CREATE TABLE IF NOT EXISTS time_grants (
                id INTEGER PRIMARY KEY,
                user TEXT NOT NULL,
                granted_at DATETIME NOT NULL,
                extra_seconds INTEGER NOT NULL,
                reason TEXT,
                processed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS app_usage (
                user TEXT NOT NULL,
                date DATE NOT NULL,
                name TEXT NOT NULL,
                seconds INTEGER NOT NULL,
                -- Whether the child chose the name, see apps.py
                own INTEGER NOT NULL,
                -- Whoever pairs the computer next must not get to see these
                pairing TEXT NOT NULL,
                PRIMARY KEY (user, date, name, pairing)
            );
            CREATE TABLE IF NOT EXISTS unsynced_days (
                date DATE NOT NULL,
                pairing TEXT NOT NULL,
                PRIMARY KEY (date, pairing)
            );
        """)
        with self._lock:
            self._conn.commit()

    def record_session_start(self, user: str, started_at: datetime) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sessions (user, started_at) VALUES (?, ?)",
                (user, started_at.isoformat()),
            )
            self._conn.commit()
            return cur.lastrowid

    def record_session_end(self, session_id: int, ended_at: datetime):
        with self._lock:
            self._conn.execute(
                """UPDATE sessions
                   SET ended_at = ?,
                       duration_seconds = CAST(
                           (julianday(?) - julianday(started_at)) * 86400 AS INTEGER
                       )
                   WHERE id = ?""",
                (ended_at.isoformat(), ended_at.isoformat(), session_id),
            )
            self._conn.commit()

    def add_usage_seconds(self, user: str, day: date, seconds: int):
        """Counts on in memory while it cannot be written: a full disk must not stop the clock."""
        key = (user, day.isoformat())
        with self._lock:
            self._unsaved[key] = self._unsaved.get(key, 0) + seconds
            self._save()

    @property
    def saved(self) -> bool:
        with self._lock:
            return not self._unsaved and not self._unsaved_grants

    def save(self):
        """Tries again what could not be written."""
        with self._lock:
            self._save()

    def _save(self):
        if not self._unsaved and not self._unsaved_grants:
            return
        try:
            self._conn.executemany(
                """INSERT INTO daily_usage (user, date, total_seconds)
                   VALUES (?, ?, ?)
                   ON CONFLICT(user, date)
                   DO UPDATE SET total_seconds = total_seconds + excluded.total_seconds""",
                [(*key, seconds) for key, seconds in self._unsaved.items()],
            )
            self._conn.executemany(
                "INSERT INTO time_grants (user, granted_at, extra_seconds, reason) VALUES (?, ?, ?, ?)",
                self._unsaved_grants,
            )
            self._conn.commit()
            self._unsaved.clear()
            self._unsaved_grants.clear()
        except Exception as e:
            logger.error("Could not save the time used or given, keeping it in memory: %s", e)
            # Or a later commit would save it, and it would count twice
            self._conn.rollback()

    def get_usage_today(self, user: str, day: date) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT total_seconds FROM daily_usage WHERE user = ? AND date = ?",
                (user, day.isoformat()),
            ).fetchone()
            unsaved = self._unsaved.get((user, day.isoformat()), 0)
        return (row["total_seconds"] if row else 0) + unsaved

    def add_app_seconds(self, user: str, day: date, apps: Running, seconds: int, pairing: str):
        key = (user, day.isoformat(), pairing)
        with self._lock:
            before = {r["name"] for r in self._conn.execute(
                "SELECT name FROM app_usage WHERE user = ? AND date = ? AND pairing = ? AND own", key)}
            # The child can think of any number of names, but not fill the list or the disk with them
            new = sorted(apps.own - before)
            kept = new[:max(0, MAX_OWN_NAMES - len(before))]
            own = (apps.own & before) | set(kept)
            known = apps.known | ({INCOMPLETE} if len(kept) < len(new) else set())
            self._conn.executemany(
                """INSERT INTO app_usage (user, date, pairing, name, seconds, own) VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user, date, name, pairing) DO UPDATE SET seconds = seconds + excluded.seconds""",
                [(*key, name, seconds, name not in known) for name in known | own],
            )
            self._conn.commit()

    def mark_unsynced(self, day: date, pairing: str):
        with self._lock:
            self._conn.execute("INSERT OR IGNORE INTO unsynced_days VALUES (?, ?)", (day.isoformat(), pairing))
            self._conn.commit()

    def mark_synced(self, day: date, pairing: str):
        with self._lock:
            self._conn.execute("DELETE FROM unsynced_days WHERE date = ? AND pairing = ?", (day.isoformat(), pairing))
            self._conn.commit()

    def unsynced_day_before(self, today: date, pairing: str) -> date | None:
        """The oldest day whose final numbers have not reached the server."""
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(date) AS day FROM unsynced_days WHERE date < ? AND pairing = ?",
                (today.isoformat(), pairing)).fetchone()
        return date.fromisoformat(row["day"]) if row["day"] else None

    def forget_old_apps(self, today: date):
        """After 30 days, as on the server."""
        with self._lock:
            for table in ("app_usage", "unsynced_days"):
                self._conn.execute(f"DELETE FROM {table} WHERE date < ?", ((today - timedelta(days=30)).isoformat(),))
            self._conn.commit()

    def get_apps(self, user: str, day: date, pairing: str) -> list[dict]:
        """The longest running first."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT name, seconds FROM app_usage WHERE user = ? AND date = ? AND pairing = ?
                   ORDER BY seconds DESC, name LIMIT 100""",
                (user, day.isoformat(), pairing),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_time_grant(
        self,
        user: str,
        granted_at: datetime,
        extra_seconds: int,
        reason: Optional[str],
    ):
        with self._lock:
            # More than a day is no different, and a huge number could not be written, ever
            extra_seconds = max(-DAY_SECONDS, min(extra_seconds, DAY_SECONDS))
            self._unsaved_grants.append((user, granted_at.isoformat(), extra_seconds, reason))
            self._save()

    def get_pending_grants(self, user: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, extra_seconds, reason FROM time_grants WHERE user = ? AND processed = 0",
                (user,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_granted_seconds(self, user: str, day: date) -> int:
        with self._lock:
            row = self._conn.execute(
                """SELECT COALESCE(SUM(extra_seconds), 0) AS total FROM time_grants
                   WHERE user = ? AND date(granted_at) = ?""",
                (user, day.isoformat()),
            ).fetchone()
            unsaved = sum(seconds for name, at, seconds, _ in self._unsaved_grants
                          if name == user and at.startswith(day.isoformat()))
        return row["total"] + unsaved

    def mark_grant_processed(self, grant_id: int):
        with self._lock:
            self._conn.execute(
                "UPDATE time_grants SET processed = 1 WHERE id = ?",
                (grant_id,),
            )
            self._conn.commit()

    def get_usage_last_30_days(self, user: str, reference_date: date) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                """SELECT date, total_seconds FROM daily_usage
                   WHERE user = ? AND date >= ?
                   ORDER BY date DESC""",
                (user, (reference_date - timedelta(days=29)).isoformat()),
            ).fetchall()
        return [dict(r) for r in rows]

    def close(self):
        self.save()
        self._conn.close()
