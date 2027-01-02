from datetime import datetime, timezone, timedelta
from typing import Optional
from uuid import uuid4
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from cloud import releases
from cloud.db.session import get_db
from cloud.db.models import Device, PairingCode
from cloud.api.auth import get_current_family_id, generate_device_token, generate_pairing_code
from cloud.api.routes.children import get_child_for_family

router = APIRouter()

# Revoked devices keep their row, and so their history. The prefix marks them:
# real tokens are plain hex.
REVOKED_PREFIX = "revoked-"


# Longer than an update takes on a slow network. After this long without an answer the parent may ask for the update again
UPDATE_OVERDUE = timedelta(hours=1)


def update_available(device: Device) -> Optional[str]:
    return releases.newer_than(device.version) if device.platform == "linux" else None


def update_overdue(device: Device) -> bool:
    asked = device.update_requested_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - asked > UPDATE_OVERDUE


class PairingRequest(BaseModel):
    child_id: Optional[str] = None


class RegisterRequest(BaseModel):
    pairing_code: str
    device_name: str


@router.get("")
def list_devices(
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    devices = db.query(Device).filter_by(family_id=family_id).all()
    return [
        {
            "id": d.id,
            "name": d.name,
            "child_id": d.child_id,
            "last_seen_at": d.last_seen_at,
            "registered_at": d.registered_at,
            "connected": not d.device_token.startswith(REVOKED_PREFIX),
            "platform": d.platform,
            "version": d.version,
            "update_available": update_available(d),
            "update": {"version": d.update_version, "overdue": update_overdue(d)} if d.update_id else None,
            "update_error": d.update_error,
        }
        for d in devices
    ]


@router.post("/pairing-code", status_code=201)
def create_pairing_code(
    body: Optional[PairingRequest] = None,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    child_id = body.child_id if body else None
    if child_id is not None:
        get_child_for_family(child_id, family_id, db)
    code = generate_pairing_code()
    pending_token = generate_device_token()
    pairing = PairingCode(
        code=code,
        family_id=family_id,
        child_id=child_id,
        device_token_pending=pending_token,
        initiated_by="parent",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(pairing)
    db.commit()
    return {"code": code, "expires_in_seconds": 600}


@router.post("/register")
def register_device(body: RegisterRequest, db: Session = Depends(get_db)):
    pairing = db.query(PairingCode).filter_by(code=body.pairing_code).first()
    if not pairing:
        raise HTTPException(status_code=404, detail="Pairing code not found")
    if pairing.used_at is not None:
        raise HTTPException(status_code=410, detail="Pairing code already used")
    expires_at = pairing.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires_at:
        raise HTTPException(status_code=410, detail="Pairing code expired")

    # Mark used atomically before creating device
    pairing.used_at = datetime.now(timezone.utc)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=410, detail="Pairing code already used")

    device_token = pairing.device_token_pending or generate_device_token()
    device = Device(
        family_id=pairing.family_id,
        child_id=pairing.child_id,
        name=body.device_name,
        device_token=device_token,
    )
    db.add(device)
    db.commit()
    return {"device_token": device_token}


@router.get("/{device_id}")
def get_device(
    device_id: str,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    device = db.query(Device).filter_by(id=device_id, family_id=family_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return {"id": device.id, "name": device.name, "last_seen_at": device.last_seen_at}


@router.get("/{device_id}/users")
def list_device_users(
    device_id: str,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    device = db.query(Device).filter_by(id=device_id, family_id=family_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    return [{"id": u.id, "username": u.username, "child_id": u.child_id} for u in device.child_users]


@router.post("/{device_id}/update")
def update_device(
    device_id: str,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    """The device gets this with its next sync, see sync.py."""
    device = db.query(Device).filter_by(id=device_id, family_id=family_id).with_for_update().first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    if not device.update_id or update_overdue(device):
        version = update_available(device)
        if not version:
            raise HTTPException(status_code=409, detail="No newer version for this device")
        device.update_id = str(uuid4())
        device.update_version = version
        device.update_requested_at = datetime.now(timezone.utc)
        device.update_error = None
        db.commit()
    return {"version": device.update_version}


@router.delete("/{device_id}/token")
def revoke_device_token(
    device_id: str,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    device = db.query(Device).filter_by(id=device_id, family_id=family_id).first()
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")
    device.device_token = REVOKED_PREFIX + generate_device_token()
    for user in device.child_users:
        user.current_app = None
    db.commit()
    return {"revoked": True}
