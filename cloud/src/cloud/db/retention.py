"""Which apps a child used is nobody's business for long."""
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from cloud.db.models import DailyUsageMirror

APP_DAYS = 30
CHECK_SECONDS = 3600

_checked_at: float | None = None


def oldest_app_day():
    return datetime.now(timezone.utc).date() - timedelta(days=APP_DAYS)


def forget_old_apps(db: Session) -> None:
    """Called on every sync, of any device. The caller commits."""
    global _checked_at
    if _checked_at is not None and time.monotonic() - _checked_at < CHECK_SECONDS:
        return
    _checked_at = time.monotonic()
    db.query(DailyUsageMirror).filter(
        DailyUsageMirror.date < oldest_app_day(), DailyUsageMirror.apps.is_not(None),
    ).update({DailyUsageMirror.apps: None}, synchronize_session=False)
