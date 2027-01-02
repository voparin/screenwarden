"""Which apps a child used is nobody's business for long."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from cloud.db import session
from cloud.db.models import ChildUser, DailyUsageMirror, Device

APP_DAYS = 30
CHECK_SECONDS = 3600
logger = logging.getLogger("uvicorn.error")


def oldest_app_day():
    return datetime.now(timezone.utc).date() - timedelta(days=APP_DAYS)


def forget_old_apps() -> None:
    with Session(session.engine) as db:
        db.query(DailyUsageMirror).filter(
            DailyUsageMirror.date < oldest_app_day(), DailyUsageMirror.apps.is_not(None),
        ).update({DailyUsageMirror.apps: None}, synchronize_session=False)
        silent = db.query(Device.id).filter(
            Device.last_seen_at < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1))
        db.query(ChildUser).filter(
            ChildUser.current_app.is_not(None), ChildUser.device_id.in_(silent),
        ).update({ChildUser.current_app: None}, synchronize_session=False)
        db.commit()


async def keep_forgetting() -> None:
    """Runs as long as the server does, whether or not any device is in touch."""
    while True:
        try:
            await asyncio.to_thread(forget_old_apps)
        except Exception:
            logger.exception("Could not delete the old app lists")
        await asyncio.sleep(CHECK_SECONDS)
