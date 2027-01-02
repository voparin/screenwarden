"""Which apps a child used is nobody's business for long."""
import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from cloud.db import session
from cloud.db.models import ChildUser, DailyUsageMirror, Device, NintendoAccount

APP_DAYS = 30
CHECK_SECONDS = 3600
logger = logging.getLogger("uvicorn.error")


def oldest_app_day():
    return datetime.now(timezone.utc).date() - timedelta(days=APP_DAYS)


def keeps_apps(day) -> bool:
    """Not for days to come either, which a phone with a wrong clock reports: they would stay for years."""
    return oldest_app_day() <= day <= datetime.now(timezone.utc).date() + timedelta(days=1)


def forget_old_apps() -> None:
    with Session(session.engine) as db:
        db.query(DailyUsageMirror).filter(
            DailyUsageMirror.date < oldest_app_day(), DailyUsageMirror.apps.is_not(None),
        ).update({DailyUsageMirror.apps: None}, synchronize_session=False)
        db.query(NintendoAccount).filter(
            NintendoAccount.read_at < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=APP_DAYS),
        ).update({NintendoAccount.consoles: None, NintendoAccount.read_at: None}, synchronize_session=False)
        silent = db.query(Device.id).filter(
            Device.last_seen_at < datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1))
        db.query(ChildUser).filter(
            ChildUser.current_app.is_not(None), ChildUser.device_id.in_(silent),
        ).update({ChildUser.current_app: None}, synchronize_session=False)
        db.commit()


async def keep_forgetting() -> None:
    """Runs while the server does, whether or not any device is in touch.

    The free server sleeps when nobody needs it. What expires meanwhile goes when it wakes.
    """
    while True:
        try:
            await asyncio.to_thread(forget_old_apps)
        except Exception:
            logger.exception("Could not delete the old app lists")
        await asyncio.sleep(CHECK_SECONDS)
