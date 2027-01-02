import logging
import sqlite3
from datetime import date, datetime
from enum import Enum, auto
from screenwarden.daemon.config import UserConfig
from screenwarden.daemon.db import Database

logger = logging.getLogger(__name__)

TICK_INTERVAL_SECONDS = 30


class TrackerState(Enum):
    OK = auto()
    WARNING = auto()
    GRACE = auto()
    LOCKED = auto()


class Tracker:
    def __init__(self, username: str, db: Database, config: UserConfig):
        self._username = username
        self._db = db
        self._config = config
        self.state = TrackerState.OK
        self.seconds_left = 0

    def tick(self, active: bool, now: datetime, today: date):
        # Also writes when there is nothing to add: this tells whether it could be saved
        self._db.add_usage_seconds(self._username, today, TICK_INTERVAL_SECONDS if active else 0)

        self.refresh(today)

    def refresh(self, today: date):
        """Works out the state from today's numbers, without counting any use."""
        self._apply_pending_grants()
        used = self._db.get_usage_today(self._username, today)
        effective_limit = (
            self._config.daily_limit_seconds
            + self._db.get_granted_seconds(self._username, today)
        )

        self.seconds_left = effective_limit - used

        # Derived from today's numbers only, so a new day, a grant or a raised
        # limit always leaves LOCKED and the next lockout fires again.
        if used >= effective_limit + self._config.grace_seconds:
            self.state = TrackerState.LOCKED
        elif used >= effective_limit:
            self.state = TrackerState.GRACE
        elif used >= effective_limit - self._config.warning_seconds:
            self.state = TrackerState.WARNING
        else:
            self.state = TrackerState.OK

    def _apply_pending_grants(self):
        grants = self._db.get_pending_grants(self._username)
        for grant in grants:
            try:
                self._db.mark_grant_processed(grant["id"])
            except sqlite3.Error as e:
                # Only a note: it counts either way, and so must the limit
                logger.warning("Could not note a time grant: %s", e)
                continue
            logger.info(
                "Applied time grant: +%d seconds for %s",
                grant["extra_seconds"],
                self._username,
            )
