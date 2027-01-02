import io
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from cloud import releases
from cloud.api.app import create_app
from cloud.db.models import Base, Device, Family
from cloud.db.session import get_db

LINUX = {"platform": "linux", "version": "0.5.0"}


@pytest.fixture(autouse=True)
def newest(monkeypatch):
    monkeypatch.setattr(releases, "latest", lambda: "0.10.0")


@pytest.fixture
def parent(client):
    r = client.post("/auth/signup", json={"email": "p@test.com", "password": "pass-word-123"})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    code = client.post("/devices/pairing-code", headers=headers).json()["code"]
    token = client.post("/devices/register", json={"pairing_code": code, "device_name": "laptop"}).json()["device_token"]

    class Parent:
        def sync(self, client_info=LINUX, **extra):
            body = {"users": [{"username": "alex", "date": "2027-01-02", "total_seconds": 0, "last_sync_at": "x"}], **extra}
            if client_info:
                body["client"] = client_info
            r = client.post("/sync", json=body, headers={"X-Device-Token": token})
            assert r.status_code == 200
            return r.json()

        def device(self):
            return client.get("/devices", headers=headers).json()[0]

        def update(self, status=200):
            r = client.post(f"/devices/{self.device()['id']}/update", headers=headers)
            assert r.status_code == status
            return r.json()

    return Parent()


def test_update_runs_until_the_new_version_reports(parent):
    assert "update" not in parent.sync()
    device = parent.device()
    assert (device["version"], device["update_available"], device["update"]) == ("0.5.0", "0.10.0", None)

    parent.update()
    wanted = parent.sync()["update"]
    assert wanted["version"] == "0.10.0"
    assert parent.sync()["update"] == wanted
    assert parent.device()["update"]["version"] == "0.10.0"

    assert "update" not in parent.sync({"platform": "linux", "version": "0.10.0"})
    device = parent.device()
    assert (device["version"], device["update_available"], device["update"]) == ("0.10.0", None, None)
    parent.update(status=409)


def test_failed_update_is_shown_and_can_be_repeated(parent):
    parent.sync()
    parent.update()
    first = parent.sync()["update"]["id"]
    failed = {"update_failed": {"id": first, "error": "no network"}}
    assert "update" not in parent.sync(**failed)
    device = parent.device()
    assert (device["update"], device["update_error"]) == (None, "no network")

    parent.update()
    assert parent.device()["update_error"] is None
    # The report about the first attempt says nothing about this one
    second = parent.sync(**failed)["update"]["id"]
    assert second != first


@pytest.mark.parametrize("info", [None, {"platform": "android", "version": "0.3.0"}, {"platform": "linux", "version": "0.5.0.dev1"}])
def test_only_known_linux_versions_can_be_updated(parent, info):
    parent.sync(info)
    assert parent.device()["update_available"] is None
    parent.update(status=409)


def test_a_silent_update_can_be_asked_for_again(parent, db_session):
    parent.sync()
    parent.update()
    first = parent.sync()["update"]["id"]
    assert parent.device()["update"]["overdue"] is False
    parent.update()
    assert parent.sync()["update"]["id"] == first, "a second click must not start it twice"

    device = db_session.query(Device).one()
    device.update_requested_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=61)
    db_session.commit()
    assert parent.device()["update"]["overdue"] is True
    parent.update()
    assert parent.sync()["update"]["id"] != first


def test_an_error_goes_away_with_a_new_version(parent):
    parent.sync()
    parent.update()
    parent.sync(update_failed={"id": parent.sync()["update"]["id"], "error": "x"})
    parent.sync()
    assert parent.device()["update_error"] == "x"
    parent.sync({"platform": "linux", "version": "0.10.0"})  # installed by hand
    assert parent.device()["update_error"] is None


def test_no_error_if_the_version_got_there_by_hand(parent):
    parent.sync()
    parent.update()
    failed = {"id": parent.sync()["update"]["id"], "error": "x"}
    parent.sync({"platform": "linux", "version": "0.10.0"}, update_failed=failed)
    device = parent.device()
    assert (device["update"], device["update_error"]) == (None, None)


def test_an_update_lasts_until_the_version_is_told(parent):
    parent.sync()
    parent.update()
    assert parent.sync(client_info=None)["update"]  # what the laptop sends meanwhile
    assert parent.device()["version"] == "0.5.0" and parent.device()["update"]


def test_a_withdrawn_version_is_not_sent(parent, monkeypatch):
    parent.sync()
    parent.update()
    monkeypatch.setattr(releases, "latest", lambda: None)  # the server has just started
    assert "update" not in parent.sync()
    monkeypatch.setattr(releases, "latest", lambda: "0.10.1")
    assert parent.sync()["update"]["version"] == "0.10.1"
    monkeypatch.setattr(releases, "latest", lambda: "0.5.0")
    assert "update" not in parent.sync()
    assert parent.device()["update"] is None


def test_other_families_cannot_update_it(parent, client):
    parent.sync()
    r = client.post("/auth/signup", json={"email": "x@test.com", "password": "pass-word-123"})
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.post(f"/devices/{parent.device()['id']}/update", headers=other).status_code == 404


def test_newest_version_comes_from_pypi_and_is_kept(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(releases, "_latest", None)
    monkeypatch.setattr(releases, "_looked_up_at", None)
    answers = [b'{"info": {"version": "0.6.0"}}', b'{"info": {"version": "1.0rc1"}}', b'{"info"']
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        return io.BytesIO(answers[len(calls) - 1])

    class Thread:  # runs when the test says so
        def __init__(self, target, daemon):
            waiting.append(target)

        def start(self):
            pass

    waiting = []
    monkeypatch.setattr(releases.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(releases.threading, "Thread", Thread)
    assert releases.latest() is None and releases.latest() is None
    assert len(waiting) == 1
    waiting.pop()()
    assert releases.latest() == "0.6.0" and not waiting
    for what in ("a test version is not offered", "a broken answer changes nothing"):
        monkeypatch.setattr(releases, "_looked_up_at", releases.time.monotonic() - 601)
        assert releases.latest() == "0.6.0"
        waiting.pop()()
        assert releases.latest() == "0.6.0", what
        assert not waiting
        monkeypatch.setattr(releases, "_looked_up_at", releases._looked_up_at - 31)
        assert releases.latest() == "0.6.0"
        assert len(waiting) == 1, "a failure is tried again soon"
        waiting.clear()
    assert releases.newer_than("0.5.9") == "0.6.0"
    assert releases.newer_than("0.6.0") is None
    monkeypatch.setattr(releases, "_known_at", releases.time.monotonic() - 1201)
    assert releases.latest() is None, "it may have been withdrawn since"


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="CI only")
def test_a_request_made_during_a_sync_is_not_lost():
    engine = create_engine(os.environ["TEST_POSTGRES_URL"])
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False)
    app = create_app()

    def get_session():
        with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_session
    try:
        with sessions() as db:
            family = Family(email="race@test.com", password_hash="x")
            db.add(family)
            db.flush()
            db.add(Device(id="d", family_id=family.id, name="Laptop", device_token="t", platform="linux",
                          version="0.5.0", update_id="first", update_version="0.10.0",
                          update_requested_at=datetime(2027, 1, 1)))
            db.commit()
        with TestClient(app) as client, sessions() as parent:
            # The parent's request is under way when the report about the first one arrives
            device = parent.query(Device).with_for_update().one()
            device.update_id = "second"
            parent.flush()
            replies = []
            body = {"users": [], "client": LINUX, "update_failed": {"id": "first", "error": "x"}}
            sync = threading.Thread(target=lambda: replies.append(
                client.post("/sync", json=body, headers={"X-Device-Token": "t"})))
            sync.start()
            sync.join(1)
            assert sync.is_alive()
            parent.commit()
            sync.join(20)
        assert replies[0].json()["update"]["id"] == "second"
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP SCHEMA public CASCADE"))
            connection.execute(text("CREATE SCHEMA public"))
        engine.dispose()


def test_an_installed_version_that_does_not_work_is_told(parent):
    parent.sync()
    parent.update()
    failed = {"id": "an earlier request", "error": "the installed version does not work"}
    new = {"platform": "linux", "version": "0.10.0"}
    for _ in range(2):  # the laptop keeps repeating it
        assert "update" not in parent.sync(new, update_failed=failed)
        device = parent.device()
        assert (device["version"], device["update_error"]) == ("0.10.0", failed["error"])
    parent.sync(new)  # it works now
    assert parent.device()["update_error"] is None


def test_the_laptop_learns_of_a_newer_version(parent):
    assert parent.sync()["newer_version"] == "0.10.0"
    assert parent.sync({"platform": "linux", "version": "0.10.0"})["newer_version"] is None
    assert "newer_version" not in parent.sync({"platform": "android", "version": "0.3.0"})
