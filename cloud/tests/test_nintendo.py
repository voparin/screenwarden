import http.client
import io
import json
import time
import urllib.error
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from cryptography.fernet import Fernet

from cloud import nintendo
from cloud.api.limiter import limiter
from cloud.db import retention
from cloud.db.models import NintendoAccount

ZONE = "Europe/Budapest"
SECRET = "SESSION-SECRET"


def rule(limit=120, evening=(23, 59), morning=(0, 0)):
    hour = lambda at: at and {"hour": at[0], "minute": at[1]}
    return {"timeToPlayInOneDay": {"enabled": limit is not None, "limitTime": limit},
            "bedtime": {"enabled": evening is not None, "endingTime": hour(evening), "startingTime": hour(morning)}}


class FakeNintendo:
    """Answers by path. An int is an HTTP error, an exception is raised."""

    def __init__(self):
        today = datetime.now(ZoneInfo(ZONE)).date()
        player = lambda who, name, minutes, *games: {
            "profile": {"playerId": who, "nickname": name}, "playingTime": minutes,
            "playedGames": [{"meta": {"title": title}, "playingTime": m} for title, m in games]}
        self.seen = []
        self.replies = {
            "/connect/1.0.0/api/session_token": {"session_token": SECRET},
            "/connect/1.0.0/api/token": {"id_token": "ID-SECRET", "access_token": "x", "expires_in": 900},
            "/v3/actions/user/fetchOwnedDevices": {"ownedDevices": [{"deviceId": "D/1", "label": "Nappali\x1b"}]},
            "/v2/actions/playSummary/fetchDailySummaries": {"lastUpdatedAt": int(time.time()), "dailySummaries": [
                {"date": str(today), "playingTime": 110, "players": [
                    player("a", "alexeco", 45, ("Kirby", 45)),
                    player("s", "szofi", 30, ("Sky", 5), ("Kirby", 15))]},
                {"date": str(today - timedelta(days=5)), "playingTime": 9, "players": [player("o", "old", 9)]}]},
            "/v3/actions/parentalControlSetting/fetchParentalControlSetting": {
                "parentalControlSetting": {"unlockCode": "9684", "playTimerRegulations": {
                    "timerMode": "DAILY", "restrictionMode": "FORCED_TERMINATION", "dailyRegulations": rule()}},
                "ownedDevice": {"device": {"extraPlayingTime": None}}},
        }

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        self.seen.append((request.method, url.path, request.data, request.headers))
        reply = self.replies[url.path]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, tuple):
            raise urllib.error.HTTPError(request.full_url, reply[0], "", {}, io.BytesIO(json.dumps(reply[1]).encode()))
        return io.BytesIO(json.dumps(reply).encode())


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("NINTENDO_KEY", Fernet.generate_key().decode())
    fake = FakeNintendo()
    monkeypatch.setattr(nintendo, "_opener", fake)
    limiter.reset()
    return fake


def sign_up(client, email="p@test.com"):
    r = client.post("/auth/signup", json={"email": email, "password": "pass-word-123"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def parent(client, fake):
    return sign_up(client)


def good_link(login_url, **changes):
    query = parse_qs(urlsplit(login_url).query)
    parts = {"session_token_code": "CODE", "state": query["state"][0], **changes}
    return f"{nintendo.REDIRECT}#session_state=x&" + "&".join(f"{k}={v}" for k, v in parts.items() if v)


def connect(client, headers, **changes):
    started = client.post("/nintendo/login", headers=headers).json()
    return client.post("/nintendo", headers=headers,
                       json={"login": started["login"], "link": good_link(started["login_url"], **changes)})


def show(client, headers):
    r = client.get(f"/nintendo?tz={ZONE}", headers=headers)
    assert r.status_code == 200
    return r.json()


def test_connect_and_see_who_played(client, parent, fake, db_session):
    assert show(client, parent) == {"available": True, "connected": False}
    assert connect(client, parent).status_code == 201
    answer = show(client, parent)
    assert answer["connected"] and answer["error"] is None
    console, = answer["consoles"]
    assert (console["name"], console["minutes"], console["unknown_minutes"]) == ("Nappali", 110, 35)
    assert (console["limit_minutes"], console["bedtime"]) == (120, 23 * 60 + 59)
    assert console["remaining_minutes"] <= 10
    assert [(p["name"], p["minutes"], p["child_id"]) for p in console["players"]] == [
        ("alexeco", 45, None), ("szofi", 30, None), ("old", 0, None)]
    assert [g["name"] for g in console["players"][1]["games"]] == ["Kirby", "Sky"]

    # The login is stored encrypted, and nothing private comes back
    account = db_session.query(NintendoAccount).one()
    stored = account.token + json.dumps(account.consoles)
    assert SECRET not in stored and "9684" not in stored and SECRET not in json.dumps(answer)
    assert nintendo.decrypt(account.token) == {"token": SECRET}


def test_only_reads(client, parent, fake):
    connect(client, parent)
    show(client, parent)
    assert {(method, path) for method, path, *_ in fake.seen} == {
        ("POST", "/connect/1.0.0/api/session_token"), ("POST", "/connect/1.0.0/api/token"),
        ("GET", "/v3/actions/user/fetchOwnedDevices"), ("GET", "/v2/actions/playSummary/fetchDailySummaries"),
        ("GET", "/v3/actions/parentalControlSetting/fetchParentalControlSetting")}


def test_asks_nintendo_every_ten_minutes_at_most(client, parent, fake, db_session):
    connect(client, parent)
    show(client, parent)
    asked = len(fake.seen)
    show(client, parent)
    assert len(fake.seen) == asked
    db_session.query(NintendoAccount).one().ask_at -= timedelta(minutes=11)
    db_session.commit()
    show(client, parent)
    assert len(fake.seen) > asked


@pytest.mark.parametrize("reply, error, wait", [
    ((429, {}), "too many requests", 60), ((400, {"error": "invalid_grant"}), "expired", 24 * 60),
    ((426, {}), "outdated", 360), ((503, {}), "unreachable", 10), (TimeoutError(), "unreachable", 10),
    ({"strange": 1}, "unexpected", 10),
])
def test_after_an_error_the_last_data_stays(client, parent, fake, db_session, reply, error, wait):
    connect(client, parent)
    show(client, parent)
    db_session.query(NintendoAccount).one().ask_at -= timedelta(minutes=11)
    db_session.commit()
    fake.replies["/connect/1.0.0/api/token"] = reply
    answer = show(client, parent)
    assert answer["error"] == error and answer["consoles"][0]["minutes"] == 110
    left = db_session.query(NintendoAccount).one().ask_at - datetime.now(timezone.utc).replace(tzinfo=None)
    assert timedelta(minutes=wait - 1) < left <= timedelta(minutes=wait)
    # Connecting again helps at once
    fake.replies["/connect/1.0.0/api/token"] = {"id_token": "x"}
    connect(client, parent)
    assert show(client, parent)["error"] is None


def test_wrong_links(client, parent, fake):
    assert connect(client, parent, state="other").json()["detail"] == "login too old"
    assert connect(client, parent, session_token_code=None).json()["detail"] == "wrong link"
    started = client.post("/nintendo/login", headers=parent).json()
    for link in ("https://example.com", "", nintendo.REDIRECT):
        r = client.post("/nintendo", headers=parent, json={"login": started["login"], "link": link})
        assert (r.status_code, r.json()["detail"]) == (400, "wrong link")
    assert not fake.seen
    fake.replies["/connect/1.0.0/api/session_token"] = (400, {"error": "invalid_request"})
    assert connect(client, parent).json()["detail"] == "link refused"
    assert not show(client, parent)["connected"]


def test_a_login_started_by_another_family_is_refused(client, parent, fake):
    other = sign_up(client, "other@test.com")
    started = client.post("/nintendo/login", headers=other).json()
    r = client.post("/nintendo", headers=parent, json={"login": started["login"], "link": good_link(started["login_url"])})
    assert r.json()["detail"] == "login too old" and not fake.seen


def test_players_belong_to_children(client, parent, fake):
    connect(client, parent)
    show(client, parent)
    alex = client.post("/children", headers=parent, json={"name": "Alex"}).json()["id"]
    assert client.put("/nintendo/players/a", headers=parent, json={"child_id": alex}).status_code == 200
    of = lambda: {p["id"]: p["child_id"] for p in show(client, parent)["consoles"][0]["players"]}
    assert of() == {"a": alex, "s": None, "o": None}
    connect(client, parent)  # the login had expired
    assert of()["a"] == alex
    client.put("/nintendo/players/a", headers=parent, json={"child_id": None})
    assert of()["a"] is None

    other = sign_up(client, "other@test.com")
    assert client.put("/nintendo/players/a", headers=other, json={"child_id": None}).status_code == 404
    stranger = client.post("/children", headers=other, json={"name": "Bea"}).json()["id"]
    assert client.put("/nintendo/players/a", headers=parent, json={"child_id": stranger}).status_code == 404
    assert client.put("/nintendo/players/x", headers=parent, json={"child_id": alex}).status_code == 404
    assert show(client, other) == {"available": True, "connected": False}


def test_disconnecting_deletes_the_login(client, parent, fake, db_session):
    connect(client, parent)
    assert client.delete("/nintendo", headers=parent).status_code == 200
    assert db_session.query(NintendoAccount).count() == 0


def test_disconnected_while_nintendo_answers(client, parent, fake, db_session, monkeypatch):
    connect(client, parent)
    real = nintendo.read_consoles

    def read(*args):
        db_session.query(NintendoAccount).delete()
        db_session.commit()
        return real(*args)

    monkeypatch.setattr(nintendo, "read_consoles", read)
    assert show(client, parent) == {"available": True, "connected": False}


def test_without_a_key_it_is_off(client, parent, fake, monkeypatch):
    connect(client, parent)
    for key in ("", "not a key"):
        monkeypatch.setenv("NINTENDO_KEY", key)
        assert client.post("/nintendo/login", headers=parent).status_code == 404
        answer = show(client, parent)
        assert (answer["available"], answer["error"]) == (False, "expired")


def test_old_play_times_are_deleted(client, parent, fake, db_session):
    connect(client, parent)
    show(client, parent)
    db_session.query(NintendoAccount).one().read_at -= timedelta(days=31)
    db_session.commit()
    retention.forget_old_apps()
    db_session.expire_all()
    account = db_session.query(NintendoAccount).one()
    assert account.consoles is None and account.token


def test_needs_a_login(client, fake):
    assert client.get("/nintendo").status_code in (401, 403)


@pytest.mark.parametrize("rule, extra, at, expected", [
    ([120, 1200, 480], {}, (18, 0), (120, 1200, 45)),
    ([120, 1200, 480], {"minutes": 30}, (18, 0), (150, 1200, 75)),
    ([120, 1200, 480], {"unlimited": True}, (18, 0), (None, 1200, 120)),
    ([300, 1200, 480], {"bedtime": 1260}, (19, 30), (300, 1260, 90)),
    ([300, 1200, 480], {"bedtime": 30}, (23, 50), (300, 30, 40)),
    ([300, 1200, 0], {"bedtime": 30}, (20, 0), (300, 30, 225)),
    ([300, 1200, None], {"bedtime": 30}, (20, 0), (300, 30, 225)),
    ([300, 1200, 480], {}, (21, 0), (300, 1200, 0)),
    # It may have been moved past midnight yesterday, which nobody can tell now
    ([300, 1200, 480], {}, (0, 10), (300, 1200, None)),
    ([None, None, None], {}, (18, 0), (None, None, None)),
    ([60, None, None], {}, (18, 0), (60, None, 0)),
    ([None, 30, 480], {}, (23, 0), (None, 30, 90)),
    ([None, 30, 480], {}, (0, 10), (None, 30, 20)),
    ([None, 30, 480], {}, (1, 0), (None, 30, 0)),
    ([80, 30, 480], {}, (0, 10), (80, 30, 5)),
])
def test_what_is_left(rule, extra, at, expected):
    now = datetime(2027, 1, 2, *at, tzinfo=ZoneInfo(ZONE))
    console = {"week": [rule] * 7, "extra": {"minutes": 0, "unlimited": False, "bedtime": None, **extra}, "read_at": now.timestamp(), "updated_at": None,
               "days": {"2027-01-02": {"minutes": 75, "players": {}}}}
    state = nintendo.today(console, now)
    assert (state.limit, state.bedtime, state.remaining) == expected
    assert nintendo.today(console, now + timedelta(days=1)) is None


def test_data_from_yesterday_says_nothing_about_today(client, parent, fake, db_session):
    connect(client, parent)
    show(client, parent)
    account = db_session.query(NintendoAccount).one()
    account.consoles = [{**account.consoles[0], "read_at": account.consoles[0]["read_at"] - 86400}]
    db_session.commit()
    console, = show(client, parent)["consoles"]
    assert console["minutes"] is console["remaining_minutes"] is console["players"][0]["minutes"] is None


def test_nothing_read_yet_is_not_an_account_without_consoles(client, parent, fake, db_session):
    connect(client, parent)
    db_session.query(NintendoAccount).one().ask_at = datetime(2100, 1, 1)
    db_session.commit()
    answer = show(client, parent)
    assert (answer["pending"], answer["consoles"]) == (True, [])
    connect(client, parent)
    fake.replies["/v3/actions/user/fetchOwnedDevices"] = {"ownedDevices": []}
    answer = show(client, parent)
    assert (answer["pending"], answer["consoles"]) == (False, [])


@pytest.mark.parametrize("code, error", [(None, "unreachable"), (403, "refused"), (429, "too many requests")])
@pytest.mark.parametrize("read_before", [True, False])
def test_one_broken_console_does_not_hide_the_others(client, parent, fake, monkeypatch, db_session, read_before, code, error):
    fake.replies["/v3/actions/user/fetchOwnedDevices"]["ownedDevices"].append({"deviceId": "D2", "label": "Lite"})
    connect(client, parent)
    if read_before:
        show(client, parent)
        db_session.query(NintendoAccount).one().ask_at = None
        db_session.commit()
    real = fake.open

    def open_(request, timeout):
        if "deviceId=D2" in request.full_url:
            if code:
                raise urllib.error.HTTPError(request.full_url, code, "", {}, io.BytesIO())
            raise http.client.IncompleteRead(b"")
        return real(request, timeout)

    monkeypatch.setattr(fake, "open", open_)
    answer = show(client, parent)
    assert answer["error"] is None
    good, bad = answer["consoles"]
    assert (good["minutes"], good["error"], bad["error"]) == (110, None, error)
    assert bad["minutes"] == (110 if read_before else None)


def test_limits_by_weekday():
    days = {name: rule(60 + i, None) for i, name in enumerate(nintendo.DAYS)}
    rules = nintendo._rules({"parentalControlSetting": {"playTimerRegulations": {
        "timerMode": "EACH_DAY_OF_THE_WEEK", "eachDayOfTheWeekRegulations": days}}})
    assert rules["week"] == [[60 + i, None, None] for i in range(7)]


def test_a_console_that_did_not_report_today(client, parent, fake):
    daily = fake.replies["/v2/actions/playSummary/fetchDailySummaries"]
    del daily["dailySummaries"][0]
    connect(client, parent)
    console, = show(client, parent)["consoles"]
    assert console["minutes"] == 0  # it reported, and nobody played
    daily["lastUpdatedAt"] -= 86400
    connect(client, parent)
    console, = show(client, parent)["consoles"]
    assert console["minutes"] is None and console["error"] is None


def test_a_strange_time_does_not_break_the_page(client, parent, fake):
    daily = fake.replies["/v2/actions/playSummary/fetchDailySummaries"]
    for strange in (time.time() * 1000, 1e300, -5, "x", None):
        daily["lastUpdatedAt"] = strange
        connect(client, parent)
        assert show(client, parent)["consoles"][0]["minutes"] == 110


def test_a_slow_nintendo_does_not_keep_the_page_waiting(fake, monkeypatch):
    fake.replies["/v3/actions/user/fetchOwnedDevices"]["ownedDevices"].append({"deviceId": "D2"})
    clock = [0]
    monkeypatch.setattr(nintendo.time, "monotonic", lambda: clock[0])
    real = fake.open
    monkeypatch.setattr(fake, "open", lambda *a, **k: (clock.__setitem__(0, clock[0] + 11), real(*a, **k))[1])
    assert [c["error"] for c in nintendo.read_consoles("x", ZONE)] == [None, "unreachable"]


def test_connected_again_while_another_page_asks(client, parent, fake, db_session, monkeypatch):
    connect(client, parent)
    from cloud.api.routes import nintendo as routes
    real = routes._refresh

    def refresh(account, zone, db):
        db.expunge(account)  # loaded before the other page connected
        connect(client, parent)
        real(account, zone, db)

    monkeypatch.setattr(routes, "_refresh", refresh)
    assert show(client, parent)["pending"]
    monkeypatch.setattr(routes, "_refresh", real)
    assert show(client, parent)["consoles"]


def test_refused_for_every_console_means_connecting_again(client, parent, fake):
    fake.replies["/v2/actions/playSummary/fetchDailySummaries"] = (403, {})
    connect(client, parent)
    assert show(client, parent)["error"] == "refused"


def test_old_data_of_a_broken_console_is_not_kept(fake):
    fake.replies["/v2/actions/playSummary/fetchDailySummaries"] = (500, {})
    before = {**nintendo.NOTHING_READ, "id": "D/1", "players": {"a": "alexeco"}}
    for days, kept in ((29, True), (31, False)):
        console, = nintendo.read_consoles("x", ZONE, [{**before, "read_at": time.time() - days * 86400}])
        assert bool(console["players"]) == kept
