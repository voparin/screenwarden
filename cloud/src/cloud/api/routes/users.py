from datetime import datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from cloud.db.session import get_db
from cloud.db.models import ChildUser, DailyUsageMirror, Command, ConfigMirror, Device
from cloud.db.retention import oldest_app_day
from cloud.api.auth import get_current_family_id
from cloud.api.routes.children import get_child_for_family

router = APIRouter()

# The phone syncs every 30 seconds while its screen is on
IN_USE = timedelta(seconds=75)


def get_user_for_family(user_id: str, family_id: str, db: Session) -> ChildUser:
    user = db.query(ChildUser).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    device = db.query(Device).filter_by(id=user.device_id, family_id=family_id).first()
    if not device:
        raise HTTPException(status_code=403, detail="Access denied")
    return user


def get_zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (KeyError, ValueError, OSError):
        raise HTTPException(status_code=422, detail="Unknown time zone")


def granted_seconds_today(user_id: str, zone: ZoneInfo, now: datetime, db: Session) -> tuple[int, int]:
    """Extra time that counts today, as (applied, still waiting for the device).

    The device adds a grant to the day it picks it up, so that is what decides
    the day here too, not when the parent created it.
    """
    today = now.astimezone(zone).date()

    def utc_midnight(day):
        # The database holds naive UTC timestamps
        return datetime.combine(day, time.min, zone).astimezone(timezone.utc).replace(tzinfo=None)

    grants = db.query(Command).filter_by(user_id=user_id, type="grant")
    applied = grants.filter(
        Command.picked_up_at >= utc_midnight(today),
        Command.picked_up_at < utc_midnight(today + timedelta(days=1)),
    )
    pending = grants.filter(Command.picked_up_at.is_(None))
    return (
        sum(c.payload["extra_seconds"] for c in applied),
        sum(c.payload["extra_seconds"] for c in pending),
    )


@router.get("/{user_id}/today")
def get_today(
    user_id: str,
    tz: str = "UTC",
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    user = get_user_for_family(user_id, family_id, db)
    zone = get_zone(tz)
    now = datetime.now(timezone.utc)
    today = now.astimezone(zone).date()
    row = db.query(DailyUsageMirror).filter_by(user_id=user.id, date=today).first()
    cfg = db.query(ConfigMirror).filter_by(user_id=user.id).first()
    total = row.total_seconds if row else 0
    applied, pending = granted_seconds_today(user.id, zone, now, db)
    limit_sec = (cfg.daily_limit_minutes * 60 + applied + pending) if cfg else None
    seen = user.device.last_seen_at
    in_use = seen is not None and now - seen.replace(tzinfo=timezone.utc) < IN_USE
    has_apps = db.query(DailyUsageMirror.id).filter(
        DailyUsageMirror.user_id == user.id, DailyUsageMirror.date >= oldest_app_day(),
        DailyUsageMirror.apps.is_not(None),
    ).first() is not None
    return {
        "date": str(today),
        "total_seconds": total,
        "daily_limit_minutes": cfg.daily_limit_minutes if cfg else None,
        "warning_minutes": cfg.warning_minutes if cfg else None,
        "grace_minutes": cfg.grace_minutes if cfg else None,
        "extra_seconds": applied,
        "pending_extra_seconds": pending,
        "remaining_seconds": max(0, limit_sec - total) if cfg else None,
        "apps": row.apps if row else None,
        "current_app": user.current_app if in_use else None,
        "has_apps": has_apps,
    }


@router.get("/{user_id}/history")
def get_history(
    user_id: str,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    user = get_user_for_family(user_id, family_id, db)
    rows = (
        db.query(DailyUsageMirror)
        .filter_by(user_id=user.id)
        .order_by(DailyUsageMirror.date.desc())
        .limit(30)
        .all()
    )
    oldest = oldest_app_day()
    return [
        {"date": str(r.date), "total_seconds": r.total_seconds, "apps": r.apps if r.date >= oldest else None}
        for r in rows
    ]


class AssignRequest(BaseModel):
    child_id: str


@router.put("/{user_id}/child")
def assign_child(
    user_id: str,
    body: AssignRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    user = get_user_for_family(user_id, family_id, db)
    user.child_id = get_child_for_family(body.child_id, family_id, db).id
    db.commit()
    return {"id": user.id, "child_id": user.child_id}


class GrantRequest(BaseModel):
    extra_minutes: int = Field(..., gt=0, description="Must be positive")
    reason: Optional[str] = None


@router.post("/{user_id}/grants", status_code=201)
def create_grant(
    user_id: str,
    body: GrantRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    user = get_user_for_family(user_id, family_id, db)
    cmd = Command(
        user_id=user.id,
        type="grant",
        payload={"extra_seconds": body.extra_minutes * 60, "reason": body.reason},
    )
    db.add(cmd)
    db.commit()
    return {"id": cmd.id, "extra_seconds": body.extra_minutes * 60}


class ConfigRequest(BaseModel):
    daily_limit_minutes: int = Field(..., gt=0)
    warning_minutes: int = Field(..., ge=0)
    grace_minutes: int = Field(..., ge=0)


@router.put("/{user_id}/config")
def update_config(
    user_id: str,
    body: ConfigRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    user = get_user_for_family(user_id, family_id, db)
    cfg = db.query(ConfigMirror).filter_by(user_id=user.id).first()
    if cfg:
        cfg.daily_limit_minutes = body.daily_limit_minutes
        cfg.warning_minutes = body.warning_minutes
        cfg.grace_minutes = body.grace_minutes
        cfg.updated_at = datetime.now(timezone.utc)
    else:
        cfg = ConfigMirror(
            user_id=user.id,
            daily_limit_minutes=body.daily_limit_minutes,
            warning_minutes=body.warning_minutes,
            grace_minutes=body.grace_minutes,
        )
        db.add(cfg)
    cmd = Command(
        user_id=user.id,
        type="config_change",
        payload={
            "daily_limit_minutes": body.daily_limit_minutes,
            "warning_minutes": body.warning_minutes,
            "grace_minutes": body.grace_minutes,
        },
    )
    db.add(cmd)
    db.commit()
    return {"daily_limit_minutes": cfg.daily_limit_minutes}
