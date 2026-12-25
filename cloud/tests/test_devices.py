import pytest


def signup_and_token(client, email="parent@test.com"):
    r = client.post("/auth/signup", json={"email": email, "password": "secret"})
    return r.json()["access_token"]


def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


def test_list_devices_empty(client):
    token = signup_and_token(client)
    r = client.get("/devices", headers=auth_headers(token))
    assert r.status_code == 200
    assert r.json() == []


def test_parent_initiated_pairing_code(client):
    token = signup_and_token(client)
    r = client.post("/devices/pairing-code", headers=auth_headers(token))
    assert r.status_code == 201
    data = r.json()
    assert data["code"].startswith("SW-")
    assert len(data["code"]) == 9


def test_daemon_register_with_parent_code(client):
    token = signup_and_token(client)
    code_r = client.post("/devices/pairing-code", headers=auth_headers(token))
    code = code_r.json()["code"]
    r = client.post("/devices/register", json={"pairing_code": code, "device_name": "Test laptop"})
    assert r.status_code == 200
    assert "device_token" in r.json()


def test_daemon_register_nonexistent_code_returns_404(client):
    r = client.post("/devices/register", json={"pairing_code": "SW-ZZZZZZ", "device_name": "x"})
    assert r.status_code == 404


def test_list_devices_after_registration(client):
    token = signup_and_token(client)
    code = client.post("/devices/pairing-code", headers=auth_headers(token)).json()["code"]
    client.post("/devices/register", json={"pairing_code": code, "device_name": "Laptop"})
    r = client.get("/devices", headers=auth_headers(token))
    assert r.status_code == 200
    assert len(r.json()) == 1
    assert r.json()[0]["name"] == "Laptop"


def test_revoked_device_is_listed_as_disconnected_and_cannot_sync(client):
    tokens = client.post("/auth/signup", json={"email": "revoke@test.com", "password": "pw"}).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    code = client.post("/devices/pairing-code", headers=headers).json()["code"]
    device_token = client.post(
        "/devices/register", json={"pairing_code": code, "device_name": "Laptop"}
    ).json()["device_token"]
    [device] = client.get("/devices", headers=headers).json()
    assert device["connected"] is True

    assert client.delete(f"/devices/{device['id']}/token", headers=headers).status_code == 200
    [device] = client.get("/devices", headers=headers).json()
    assert device["connected"] is False
    r = client.post("/sync", headers={"X-Device-Token": device_token}, json={"users": []})
    assert r.status_code == 401
