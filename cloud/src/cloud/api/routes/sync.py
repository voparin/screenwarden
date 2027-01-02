from datetime import datetime, timezone, date as date_type
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Header, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from cloud import releases
from cloud.db.retention import keeps_apps
from cloud.db.session import get_db
from cloud.db.models import Device, ChildUser, DailyUsageMirror, Command, ConfigMirror
from cloud.api.limiter import sync_limiter as limiter

router = APIRouter()


MAX_APPS = 100
# From the laptop's updater.py: the version is the one asked for, and it does not work
INSTALLED_IS_BROKEN = "the installed version does not work"
MAX_APP_NAME = 100


class AppEntry(BaseModel):
    name: str
    seconds: int


class UserSyncEntry(BaseModel):
    username: str
    date: str
    total_seconds: int
    last_sync_at: str
    # Left out by devices that cannot tell. Too much is cut off and not refused,
    # because a refused sync would also hold up extra time.
    apps: Optional[List[AppEntry]] = None
    current_app: Optional[str] = None


class Ack(BaseModel):
    id: str
    applied_at: float  # Unix time; decides which day the extra time belongs to


class Client(BaseModel):
    platform: str = Field(max_length=20)
    version: str = Field(max_length=40)


class UpdateFailed(BaseModel):
    id: str
    error: str


class SyncRequest(BaseModel):
    users: List[UserSyncEntry]
    # The commands the device has carried out. A device that sends this list, even
    # an empty one, gets each command until it confirms it, so a lost reply loses nothing.
    acks: Optional[List[Ack]] = None
    client: Optional[Client] = None
    update_failed: Optional[UpdateFailed] = None


def clean_name(name: str) -> str:
    """Apps name themselves, and Postgres refuses some characters, which would fail the whole sync."""
    return "".join(c for c in name if c.isprintable())[:MAX_APP_NAME]


def clean(apps: List[AppEntry]) -> list[dict]:
    longest = sorted((a for a in apps if a.seconds > 0), key=lambda a: -a.seconds)[:MAX_APPS]
    return [{"name": clean_name(a.name), "seconds": min(a.seconds, 86400)} for a in longest]


def get_device_from_token(
    x_device_token: str = Header(...),
    db: Session = Depends(get_db),
) -> Device:
    device = db.query(Device).filter_by(device_token=x_device_token).first()
    if not device:
        raise HTTPException(status_code=401, detail="Invalid device token")
    device.last_seen_at = datetime.now(timezone.utc)
    db.commit()
    return device


@router.post("/sync")
@limiter.limit("12/minute")
def sync(
    request: Request,
    body: SyncRequest,
    device: Device = Depends(get_device_from_token),
    db: Session = Depends(get_db),
):
    commands_out = []
    config_out = {}

    # The parent may be asking for an update right now, see update_device
    db.refresh(device, with_for_update=True)
    newest = releases.latest()  # on every sync, which keeps it fresh for the parent page too
    # Devices leave this out until an update has proven itself
    if body.client:
        if body.client.version != device.version:
            device.update_error = None
        # The laptop repeats this one until that version has worked for a while
        if body.update_failed and body.update_failed.error == INSTALLED_IS_BROKEN:
            device.update_error = INSTALLED_IS_BROKEN
        elif device.update_error == INSTALLED_IS_BROKEN:
            device.update_error = None
        device.platform, device.version = body.client.platform, body.client.version
    if device.update_id:
        have = releases.parse(device.version)
        reached = have and have >= releases.parse(device.update_version)
        failed = body.update_failed and body.update_failed.id == device.update_id and not reached
        if failed:
            device.update_error = body.update_failed.error[:300]
        if failed or reached:
            device.update_id = device.update_version = device.update_requested_at = None
    send_update = device.update_id is not None
    if send_update and body.client:
        # Not started yet, maybe asked for days ago: that version may have been withdrawn since
        if newest:
            device.update_version = newest
            if not releases.newer_than(device.version):
                device.update_id = device.update_version = device.update_requested_at = None
        send_update = device.update_id is not None and newest is not None

    if body.acks:
        applied = {ack.id: ack.applied_at for ack in body.acks}
        confirmed = db.query(Command).join(ChildUser).filter(
            ChildUser.device_id == device.id, Command.id.in_(applied), Command.picked_up_at.is_(None))
        now = datetime.now(timezone.utc)
        for cmd in confirmed:
            # The database holds naive UTC timestamps
            created = cmd.created_at.replace(tzinfo=timezone.utc)
            at = min(max(applied[cmd.id], created.timestamp()), now.timestamp())
            cmd.picked_up_at = datetime.fromtimestamp(at, timezone.utc)
        db.flush()

    for entry in body.users:
        user = db.query(ChildUser).filter_by(device_id=device.id, username=entry.username).first()
        if not user:
            # On a shared computer only the parent can tell who is who. The same goes
            # for a name that was not this child's before, on this computer paired again.
            alone = len(body.users) == 1 and not db.query(ChildUser).filter_by(device_id=device.id).first()
            if alone:
                earlier = db.query(ChildUser).join(Device).filter(
                    Device.family_id == device.family_id, ChildUser.username == entry.username)
                alone = all(other.child_id == device.child_id for other in earlier)
            user = ChildUser(
                device_id=device.id, username=entry.username, child_id=device.child_id if alone else None)
            db.add(user)
            db.flush()

        # Parse date with error handling
        try:
            entry_date = date_type.fromisoformat(entry.date)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"Invalid date format: {entry.date}")

        # Upsert daily usage mirror
        usage = db.query(DailyUsageMirror).filter_by(
            user_id=user.id, date=entry_date
        ).first()
        if usage:
            usage.total_seconds = entry.total_seconds
            usage.synced_at = datetime.now(timezone.utc)
        else:
            usage = DailyUsageMirror(
                user_id=user.id,
                date=entry_date,
                total_seconds=entry.total_seconds,
            )
            db.add(usage)
        user.current_app = clean_name(entry.current_app) if entry.current_app else None
        if entry.apps is not None and keeps_apps(entry_date):
            usage.apps = clean(entry.apps)

        # Collect pending commands (not yet picked up)
        pending = db.query(Command).filter_by(user_id=user.id, picked_up_at=None).all()
        for cmd in pending:
            commands_out.append({
                "id": cmd.id,
                "username": entry.username,
                "type": cmd.type,
                "payload": cmd.payload,
            })
            if body.acks is None:
                cmd.picked_up_at = datetime.now(timezone.utc)

        # Collect config
        cfg = db.query(ConfigMirror).filter_by(user_id=user.id).first()
        if cfg:
            config_out[entry.username] = {
                "daily_limit_minutes": cfg.daily_limit_minutes,
                "warning_minutes": cfg.warning_minutes,
                "grace_minutes": cfg.grace_minutes,
            }

    reply = {"commands": commands_out, "config": config_out}
    if device.platform == "linux":
        # For the parent's tray icon
        reply["newer_version"] = releases.newer_than(device.version)
    if send_update:
        reply["update"] = {"id": device.update_id, "version": device.update_version}
    db.commit()
    return reply
