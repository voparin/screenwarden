import pytest
from datetime import date, datetime, timedelta, timezone
from cloud.db.models import Family, Device, ChildUser, DailyUsageMirror, Command, ConfigMirror
from cloud.api.auth import generate_device_token, create_access_token


def make_family_device_user(db_session):
    family = Family(email="p@test.com", password_hash="x")
    db_session.add(family)
    db_session.flush()
    device = Device(family_id=family.id, name="Laptop", device_token=generate_device_token())
    db_session.add(device)
    db_session.flush()
    user = ChildUser(device_id=device.id, username="jakob")
    db_session.add(user)
    cfg = ConfigMirror(user_id=user.id, daily_limit_minutes=120, warning_minutes=5, grace_minutes=5)
    db_session.add(cfg)
    db_session.commit()
    token = create_access_token({"sub": family.id, "type": "access"})
    return user, token


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def test_today_returns_usage(client, db_session):
    user, token = make_family_device_user(db_session)
    db_session.add(DailyUsageMirror(user_id=user.id, date=date.today(), total_seconds=3600))
    db_session.commit()
    r = client.get(f"/users/{user.id}/today", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["total_seconds"] == 3600
    assert r.json()["daily_limit_minutes"] == 120


def test_today_returns_zero_if_no_row(client, db_session):
    user, token = make_family_device_user(db_session)
    r = client.get(f"/users/{user.id}/today", headers=auth(token))
    assert r.status_code == 200
    assert r.json()["total_seconds"] == 0


def test_history_returns_rows(client, db_session):
    user, token = make_family_device_user(db_session)
    db_session.add(DailyUsageMirror(user_id=user.id, date=date(2026, 8, 27), total_seconds=1800))
    db_session.add(DailyUsageMirror(user_id=user.id, date=date(2026, 8, 28), total_seconds=3600))
    db_session.commit()
    r = client.get(f"/users/{user.id}/history", headers=auth(token))
    assert r.status_code == 200
    assert len(r.json()) == 2


def test_grant_creates_command(client, db_session):
    user, token = make_family_device_user(db_session)
    r = client.post(f"/users/{user.id}/grants", json={"extra_minutes": 15, "reason": "done"}, headers=auth(token))
    assert r.status_code == 201
    cmd = db_session.query(Command).first()
    assert cmd.type == "grant"
    assert cmd.payload["extra_seconds"] == 900


def test_config_update_creates_command_and_updates_mirror(client, db_session):
    user, token = make_family_device_user(db_session)
    r = client.put(f"/users/{user.id}/config", json={"daily_limit_minutes": 60, "warning_minutes": 10, "grace_minutes": 3}, headers=auth(token))
    assert r.status_code == 200
    db_session.expire_all()
    cfg = db_session.query(ConfigMirror).filter_by(user_id=user.id).first()
    assert cfg.daily_limit_minutes == 60
    cmd = db_session.query(Command).filter_by(type="config_change").first()
    assert cmd.payload["daily_limit_minutes"] == 60


@pytest.fixture
def clock(monkeypatch):
    """Set the time the users routes see, as a UTC datetime."""
    import cloud.api.routes.users as users_module

    def set_now(*args):
        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(*args, tzinfo=timezone.utc).astimezone(tz)
        monkeypatch.setattr(users_module, "datetime", FixedDatetime)
    return set_now


def get_today(client, user, token, tz=None):
    r = client.get(f"/users/{user.id}/today", headers=auth(token), params={"tz": tz} if tz else {})
    assert r.status_code == 200
    return r.json()


def add_grant(db_session, user, minutes, picked_up_at):
    db_session.add(Command(
        user_id=user.id, type="grant", payload={"extra_seconds": minutes * 60, "reason": None},
        picked_up_at=picked_up_at,
    ))
    db_session.commit()


def test_today_uses_the_parents_time_zone(client, db_session, clock):
    user, token = make_family_device_user(db_session)
    db_session.add(DailyUsageMirror(user_id=user.id, date=date(2026, 7, 1), total_seconds=6000))
    db_session.add(DailyUsageMirror(user_id=user.id, date=date(2026, 7, 2), total_seconds=60))
    db_session.commit()
    clock(2026, 7, 1, 22, 30)  # 00:30 on 2 July in Budapest
    assert get_today(client, user, token)["total_seconds"] == 6000
    budapest = get_today(client, user, token, "Europe/Budapest")
    assert budapest["total_seconds"] == 60
    assert budapest["date"] == "2026-07-02"


@pytest.mark.parametrize("tz", ["Nowhere/Land", "../../etc/passwd", "", "Europe"])
def test_today_rejects_unknown_time_zone(client, db_session, tz):
    user, token = make_family_device_user(db_session)
    r = client.get(f"/users/{user.id}/today", headers=auth(token), params={"tz": tz})
    assert r.status_code == 422


def test_time_left_includes_extra_time(client, db_session, clock):
    user, token = make_family_device_user(db_session)
    db_session.add(DailyUsageMirror(user_id=user.id, date=date(2026, 7, 2), total_seconds=7200))
    clock(2026, 7, 2, 10)
    add_grant(db_session, user, 5, datetime(2026, 7, 1, 21, 59))   # yesterday in Budapest
    add_grant(db_session, user, 15, datetime(2026, 7, 1, 22, 0))   # today in Budapest
    add_grant(db_session, user, 30, None)                          # not picked up yet
    today = get_today(client, user, token, "Europe/Budapest")
    assert today["extra_seconds"] == 15 * 60
    assert today["pending_extra_seconds"] == 30 * 60
    assert today["remaining_seconds"] == 45 * 60


def test_grant_picked_up_by_sync_counts_today(client, db_session):
    user, token = make_family_device_user(db_session)
    client.post(f"/users/{user.id}/grants", json={"extra_minutes": 10}, headers=auth(token))
    assert get_today(client, user, token)["pending_extra_seconds"] == 600
    r = client.post("/sync", headers={"X-Device-Token": user.device.device_token}, json={"users": [{
        "username": "jakob", "date": date.today().isoformat(), "total_seconds": 0, "last_sync_at": "x"}]})
    assert len(r.json()["commands"]) == 1
    today = get_today(client, user, token)
    assert (today["extra_seconds"], today["pending_extra_seconds"]) == (600, 0)


def test_today_without_cloud_limit(client, db_session):
    user, token = make_family_device_user(db_session)
    db_session.query(ConfigMirror).delete()
    db_session.commit()
    today = get_today(client, user, token)
    assert today["daily_limit_minutes"] is None
    assert today["remaining_seconds"] is None


def apps_entry(day, apps, **more):
    return {"username": "Alex", "date": str(day), "total_seconds": 100, "last_sync_at": "x", "apps": apps, **more}


def test_apps_of_each_day(client, db_session):
    from cloud.db import retention
    user, token = make_family_device_user(db_session)
    user.username = "Alex"
    db_session.commit()
    today = datetime.now(timezone.utc).date()

    def sync(*entries):
        r = client.post("/sync", headers={"X-Device-Token": user.device.device_token}, json={"users": entries})
        assert r.status_code == 200

    def history():
        return {row["date"]: row["apps"] for row in client.get(f"/users/{user.id}/history", headers=auth(token)).json()}

    many = [{"name": "y" * 500, "seconds": n} for n in range(150)]
    assert get_today(client, user, token)["has_apps"] is False
    sync(apps_entry(today - timedelta(days=1), many))
    assert get_today(client, user, token)["has_apps"] is True, "yesterday's can be opened today"
    sync(apps_entry(today, [{"name": "Chrome", "seconds": 5}, {"name": "You\0Tube", "seconds": 90}], current_app="You\0Tube"))
    got = get_today(client, user, token)
    assert got["apps"] == [{"name": "YouTube", "seconds": 90}, {"name": "Chrome", "seconds": 5}]
    assert got["current_app"] == "YouTube"
    user.device.last_seen_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    db_session.commit()
    assert get_today(client, user, token)["current_app"] is None, "the phone is not in use"
    yesterday = history()[str(today - timedelta(days=1))]
    assert len(yesterday) == 100 and yesterday[0] == {"name": "y" * 100, "seconds": 149}

    # A device that does not tell leaves what is known alone
    entry = apps_entry(today, None)
    del entry["apps"]
    sync(entry)
    assert len(history()[str(today)]) == 2
    assert get_today(client, user, token)["current_app"] is None

    # After 30 days only the total stays, and a late report does not bring the apps back
    row = db_session.query(DailyUsageMirror).filter_by(date=today).one()
    row.date = old = today - timedelta(days=31)
    db_session.commit()
    user.current_app = "YouTube"
    user.device.last_seen_at = datetime.now(timezone.utc) - timedelta(hours=2)
    db_session.commit()
    retention.forget_old_apps()
    db_session.expire_all()
    assert row.apps is None and row.total_seconds == 100
    assert user.current_app is None
    assert len(history()[str(today - timedelta(days=1))]) == 100
    sync(apps_entry(old, many))
    assert history()[str(old)] is None
    ahead = today + timedelta(days=400)  # a phone with a wrong clock
    sync(apps_entry(ahead, many))
    assert history()[str(ahead)] is None

    sync(apps_entry(today, many, current_app="YouTube"))
    client.delete(f"/devices/{user.device_id}/token", headers=auth(token))
    db_session.expire_all()
    assert user.current_app is None
