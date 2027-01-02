"""The parent's Nintendo account: connecting it, and what was played on its consoles."""
import logging
from datetime import datetime, timedelta, timezone

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cloud import nintendo
from cloud.api.auth import get_current_family_id
from cloud.api.limiter import limiter
from cloud.api.routes.children import get_child_for_family
from cloud.api.routes.users import get_zone
from cloud.db.models import NintendoAccount
from cloud.db.session import get_db

router = APIRouter()
logger = logging.getLogger("uvicorn.error")

# Only when the parent looks, and not more often than this: Nintendo should not notice us
ASK_AGAIN = timedelta(minutes=10)
AFTER = {"too many requests": timedelta(hours=1), "expired": timedelta(days=1), "outdated": timedelta(hours=6)}


class ConnectRequest(BaseModel):
    login: str = Field(..., max_length=2000)
    link: str = Field(..., max_length=10_000)


class PlayerRequest(BaseModel):
    child_id: str | None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # as in the database


def _need_key():
    if not nintendo.available():
        raise HTTPException(status_code=404, detail="Nintendo is not set up on this server")


def _account(family_id: str, db: Session) -> NintendoAccount:
    # Locked, because all assignments are written back together
    account = db.query(NintendoAccount).filter_by(family_id=family_id).with_for_update().first()
    if not account:
        raise HTTPException(status_code=404, detail="Nintendo is not connected")
    return account


@router.post("/login", dependencies=[Depends(_need_key)])
def start_login(family_id: str = Depends(get_current_family_id)):
    return nintendo.start_login(family_id)


@router.post("", status_code=201, dependencies=[Depends(_need_key)])
@limiter.limit("10/minute")
def connect(
    request: Request,
    body: ConnectRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    try:
        token = nintendo.finish_login(family_id, body.login, body.link)
    except nintendo.NintendoError as e:
        raise HTTPException(status_code=400, detail=e.code)
    account = db.query(NintendoAccount).filter_by(family_id=family_id).first()
    if not account:
        account = NintendoAccount(family_id=family_id, children={})
        db.add(account)
    # Who is who stays, for when the login had only expired
    account.token = nintendo.encrypt({"token": token})
    account.consoles = account.read_at = account.ask_at = account.error = None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Connected twice at once")
    return {"connected": True}


@router.delete("")
def disconnect(family_id: str = Depends(get_current_family_id), db: Session = Depends(get_db)):
    db.query(NintendoAccount).filter_by(family_id=family_id).delete(synchronize_session=False)
    db.commit()
    return {"connected": False}


@router.put("/players/{player_id}")
def assign_player(
    player_id: str,
    body: PlayerRequest,
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    account = _account(family_id, db)
    if not any(player_id in console["players"] for console in account.consoles or []):
        raise HTTPException(status_code=404, detail="Player not found")
    others = {player: child for player, child in account.children.items() if player != player_id}
    if body.child_id is not None:
        others[player_id] = get_child_for_family(body.child_id, family_id, db).id
    account.children = others
    db.commit()
    return {"id": player_id, "child_id": body.child_id}


@router.get("")
def get_nintendo(
    tz: str = "UTC",
    family_id: str = Depends(get_current_family_id),
    db: Session = Depends(get_db),
):
    zone = get_zone(tz)
    account = db.query(NintendoAccount).filter_by(family_id=family_id).first()
    if not account:
        return {"available": nintendo.available(), "connected": False}
    _refresh(account, zone.key, db)
    account = db.query(NintendoAccount).filter_by(family_id=family_id).first()
    if not account:  # disconnected meanwhile
        return {"available": nintendo.available(), "connected": False}
    return {
        "available": nintendo.available(),
        "connected": True,
        "error": account.error,
        # Another page is asking right now, or the server restarted meanwhile
        "pending": account.consoles is None and account.error is None,
        "consoles": [_shown(console, account, zone) for console in account.consoles or []],
    }


def _refresh(account: NintendoAccount, zone: str, db: Session):
    now = _now()
    due = or_(NintendoAccount.ask_at.is_(None), NintendoAccount.ask_at <= now)
    account_id, token, before = account.id, account.token, account.consoles
    # Of several pages open at once only one asks, and only with the newest login
    mine = db.query(NintendoAccount).filter_by(id=account_id, token=token).filter(due).update(
        {NintendoAccount.ask_at: now + ASK_AGAIN}, synchronize_session=False)
    db.commit()  # also gives the connection back while Nintendo takes its time
    if not mine:
        return
    try:
        consoles = nintendo.read_consoles(nintendo.decrypt(token)["token"], zone, before)
        changes = {NintendoAccount.consoles: consoles, NintendoAccount.read_at: _now(), NintendoAccount.error: None}
        if any(console["error"] == "too many requests" for console in consoles):
            changes[NintendoAccount.ask_at] = now + AFTER["too many requests"]
    except InvalidToken:  # another key than it was stored with
        changes = {NintendoAccount.error: "expired"}
    except nintendo.NintendoError as e:
        changes = {NintendoAccount.error: e.code, NintendoAccount.ask_at: now + AFTER.get(e.code, ASK_AGAIN)}
    except Exception as e:  # its text might hold something private
        logger.error("Could not read Nintendo's answer: %s", type(e).__name__)
        changes = {NintendoAccount.error: "unexpected"}
    # Unless it was connected again or disconnected meanwhile
    db.query(NintendoAccount).filter_by(id=account_id, token=token).update(changes, synchronize_session=False)
    db.commit()


def _shown(console: dict, account: NintendoAccount, zone) -> dict:
    now = datetime.now(zone)
    state = nintendo.today(console, now)
    played = (console["days"].get(now.date().isoformat()) or {}).get("players", {})
    players = [{
        "id": identity, "name": name, "child_id": account.children.get(identity),
        "minutes": played.get(identity, {}).get("minutes", 0) if state else None, "games": played.get(identity, {}).get("games", []),
    } for identity, name in console["players"].items()]
    return {
        "id": console["id"], "name": console["name"],
        "error": console["error"],
        # None: not known, because nothing was read today
        "minutes": state.minutes if state else None,
        # Nintendo does not say who played these
        "unknown_minutes": max(0, state.minutes - sum(player["minutes"] for player in players)) if state else None,
        "limit_minutes": state and state.limit, "remaining_minutes": state and state.remaining,
        "bedtime": state and state.bedtime,
        "stops": console["stops"],
        "updated_at": console["updated_at"],
        "players": sorted(players, key=lambda player: (-(player["minutes"] or 0), player["name"])),
    }
