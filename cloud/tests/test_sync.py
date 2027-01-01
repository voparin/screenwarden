import pytest
from datetime import date, datetime, timezone
from cloud.db.models import Device, ChildUser, DailyUsageMirror, Command, ConfigMirror, Family
from cloud.api.auth import generate_device_token, create_access_token


def setup_device(db_session):
    from cloud.db.models import Family
    family = Family(email="f@test.com", password_hash="x")
    db_session.add(family)
    db_session.flush()
    token = generate_device_token()
    device = Device(family_id=family.id, name="Laptop", device_token=token)
    db_session.add(device)
    db_session.commit()
    return device, token


def test_sync_creates_usage_mirror(client, db_session):
    device, token = setup_device(db_session)
    r = client.post(
        "/sync",
        json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 3600, "last_sync_at": "2026-08-28T10:00:00Z"}]},
        headers={"X-Device-Token": token},
    )
    assert r.status_code == 200
    row = db_session.query(DailyUsageMirror).first()
    assert row.total_seconds == 3600


def test_sync_upserts_usage(client, db_session):
    device, token = setup_device(db_session)
    for seconds in [1800, 3600]:
        client.post(
            "/sync",
            json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": seconds, "last_sync_at": "2026-08-28T10:00:00Z"}]},
            headers={"X-Device-Token": token},
        )
    assert db_session.query(DailyUsageMirror).count() == 1
    db_session.expire_all()
    assert db_session.query(DailyUsageMirror).first().total_seconds == 3600


def test_sync_returns_pending_commands(client, db_session):
    device, token = setup_device(db_session)
    # First sync to register user
    client.post(
        "/sync",
        json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "2026-08-28T10:00:00Z"}]},
        headers={"X-Device-Token": token},
    )
    user = db_session.query(ChildUser).first()
    cmd = Command(user_id=user.id, type="grant", payload={"extra_seconds": 900})
    db_session.add(cmd)
    db_session.commit()

    r = client.post(
        "/sync",
        json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 100, "last_sync_at": "2026-08-28T10:00:30Z"}]},
        headers={"X-Device-Token": token},
    )
    assert r.status_code == 200
    commands = r.json()["commands"]
    assert len(commands) == 1
    assert commands[0]["type"] == "grant"
    assert commands[0]["payload"]["extra_seconds"] == 900


def test_sync_marks_commands_picked_up(client, db_session):
    device, token = setup_device(db_session)
    client.post("/sync", json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "2026-08-28T10:00:00Z"}]}, headers={"X-Device-Token": token})
    user = db_session.query(ChildUser).first()
    cmd = Command(user_id=user.id, type="grant", payload={"extra_seconds": 300})
    db_session.add(cmd)
    db_session.commit()
    client.post("/sync", json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "2026-08-28T10:00:30Z"}]}, headers={"X-Device-Token": token})
    db_session.expire_all()
    assert db_session.query(Command).first().picked_up_at is not None


def test_sync_invalid_token_returns_401(client):
    r = client.post("/sync", json={"users": []}, headers={"X-Device-Token": "invalid"})
    assert r.status_code == 401


def test_sync_returns_config(client, db_session):
    device, token = setup_device(db_session)
    client.post("/sync", json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "2026-08-28T10:00:00Z"}]}, headers={"X-Device-Token": token})
    user = db_session.query(ChildUser).first()
    cfg = ConfigMirror(user_id=user.id, daily_limit_minutes=90, warning_minutes=5, grace_minutes=3)
    db_session.add(cfg)
    db_session.commit()
    r = client.post("/sync", json={"users": [{"username": "jakob", "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "2026-08-28T10:01:00Z"}]}, headers={"X-Device-Token": token})
    assert r.json()["config"]["jakob"]["daily_limit_minutes"] == 90


def test_sync_repeats_commands_until_confirmed(client, db_session):
    device, token = setup_device(db_session)
    other = Device(family_id=device.family_id, name="Tablet", device_token=generate_device_token())
    db_session.add(other)
    user = ChildUser(device_id=device.id, username="jakob")
    db_session.add(user)
    db_session.flush()
    cmd = Command(user_id=user.id, type="grant", payload={"extra_seconds": 300})
    db_session.add(cmd)
    db_session.commit()
    cmd_id = cmd.id

    def sync(ids, token=token, username="jakob"):
        acks = [{"id": i, "applied_at": 0} for i in ids]
        r = client.post("/sync", json={"acks": acks, "users": [{
            "username": username, "date": "2026-08-28", "total_seconds": 0, "last_sync_at": "x"}]},
            headers={"X-Device-Token": token})
        assert r.status_code == 200
        return [c["id"] for c in r.json()["commands"]]

    assert sync([]) == [cmd_id]
    # Another device cannot confirm it
    assert sync([cmd_id], other.device_token, "anna") == []
    assert sync([]) == [cmd_id]
    assert sync([cmd_id, "no-such-id"]) == []
    assert sync([]) == []
    db_session.expire_all()
    assert db_session.get(Command, cmd_id).picked_up_at is not None


def test_late_confirmation_keeps_the_time_it_was_applied(client, db_session):
    device, token = setup_device(db_session)
    user = ChildUser(device_id=device.id, username="jakob")
    db_session.add(user)
    db_session.flush()
    created = datetime(2026, 8, 28, 20, 0)
    applied = datetime(2026, 8, 28, 21, 50)
    times = {"applied": applied, "too-early": datetime(2026, 8, 1), "future": datetime(2100, 1, 1)}
    for cmd_id in times:
        db_session.add(Command(id=cmd_id, user_id=user.id, type="grant", payload={"extra_seconds": 300},
                               created_at=created))
    db_session.commit()
    before = datetime.now(timezone.utc).replace(tzinfo=None)
    r = client.post("/sync", headers={"X-Device-Token": token}, json={
        "acks": [{"id": i, "applied_at": t.replace(tzinfo=timezone.utc).timestamp()} for i, t in times.items()],
        "users": [{"username": "jakob", "date": "2026-08-29", "total_seconds": 0, "last_sync_at": "x"}]})
    assert r.json()["commands"] == []
    db_session.expire_all()
    assert db_session.get(Command, "applied").picked_up_at == applied
    assert db_session.get(Command, "too-early").picked_up_at == created
    after = datetime.now(timezone.utc).replace(tzinfo=None)
    assert before <= db_session.get(Command, "future").picked_up_at <= after
