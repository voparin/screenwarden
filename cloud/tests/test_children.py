import pytest


def parent(client, email="parent@test.com"):
    token = client.post("/auth/signup", json={"email": email, "password": "secret"}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def add_child(client, headers, name="Alex"):
    return client.post("/children", json={"name": name}, headers=headers).json()["id"]


def pair(client, headers, child_id=None):
    """The device's token."""
    body = {"json": {"child_id": child_id}} if child_id else {}
    code = client.post("/devices/pairing-code", headers=headers, **body).json()["code"]
    r = client.post("/devices/register", json={"pairing_code": code, "device_name": "Laptop"})
    return r.json()["device_token"]


def sync(client, token, *names):
    r = client.post("/sync", headers={"X-Device-Token": token}, json={"users": [
        {"username": n, "date": "2026-12-29", "total_seconds": 60, "last_sync_at": "x"} for n in names]})
    assert r.status_code == 200


def users(client, headers):
    [device] = client.get("/devices", headers=headers).json()
    rows = client.get(f"/devices/{device['id']}/users", headers=headers).json()
    return device, {u["username"]: u for u in rows}


def test_add_list_and_rename(client):
    headers = parent(client)
    alex = add_child(client, headers, "  Alex ")
    add_child(client, headers, "Bea")
    assert [c["name"] for c in client.get("/children", headers=headers).json()] == ["Alex", "Bea"]
    r = client.put(f"/children/{alex}", json={"name": "Sanyi"}, headers=headers)
    assert r.json() == {"id": alex, "name": "Sanyi"}


@pytest.mark.parametrize("name", ["", "   ", "x" * 61])
def test_bad_names(client, name):
    assert client.post("/children", json={"name": name}, headers=parent(client)).status_code == 422


def test_same_name_twice_only_in_another_family(client):
    headers = parent(client)
    add_child(client, headers)
    bea = add_child(client, headers, "Bea")
    assert client.post("/children", json={"name": "Alex"}, headers=headers).status_code == 409
    assert client.put(f"/children/{bea}", json={"name": "Alex"}, headers=headers).status_code == 409
    assert client.post("/children", json={"name": "Alex"}, headers=parent(client, "b@test.com")).status_code == 201


def test_device_paired_for_a_child_is_theirs(client):
    headers = parent(client)
    alex = add_child(client, headers)
    token = pair(client, headers, alex)
    device, none_yet = users(client, headers)
    assert device["child_id"] == alex and none_yet == {}
    sync(client, token, "alex")
    assert users(client, headers)[1]["alex"]["child_id"] == alex


def test_shared_computer_is_not_guessed(client):
    headers = parent(client)
    alex, bea = add_child(client, headers), add_child(client, headers, "Bea")
    token = pair(client, headers, alex)
    sync(client, token, "alex", "bea")
    _, found = users(client, headers)
    assert [u["child_id"] for u in found.values()] == [None, None]
    r = client.put(f"/users/{found['bea']['id']}/child", json={"child_id": bea}, headers=headers)
    assert r.status_code == 200
    assert users(client, headers)[1]["bea"]["child_id"] == bea


def test_second_user_later_is_not_guessed(client):
    headers = parent(client)
    alex = add_child(client, headers)
    token = pair(client, headers, alex)
    sync(client, token, "alex")
    sync(client, token, "bea")
    assert {n: u["child_id"] for n, u in users(client, headers)[1].items()} == {"alex": alex, "bea": None}


def test_device_from_before_can_be_assigned(client):
    headers = parent(client)
    sync(client, pair(client, headers), "alex")  # as an open old page asks for a code
    device, found = users(client, headers)
    assert device["child_id"] is None and found["alex"]["child_id"] is None
    alex = add_child(client, headers)
    client.put(f"/users/{found['alex']['id']}/child", json={"child_id": alex}, headers=headers)
    assert users(client, headers)[1]["alex"]["child_id"] == alex


def test_other_families_are_out_of_reach(client):
    ours, theirs = parent(client), parent(client, "b@test.com")
    alex, foreign = add_child(client, ours), add_child(client, theirs)
    sync(client, pair(client, ours, alex), "alex")
    user = users(client, ours)[1]["alex"]["id"]
    assert client.put(f"/children/{foreign}", json={"name": "X"}, headers=ours).status_code == 404
    assert client.post("/devices/pairing-code", json={"child_id": foreign}, headers=ours).status_code == 404
    assert client.put(f"/users/{user}/child", json={"child_id": foreign}, headers=ours).status_code == 404
    assert client.put(f"/users/{user}/child", json={"child_id": foreign}, headers=theirs).status_code == 403
    assert client.get("/children").status_code in (401, 403)


def test_paired_again_for_another_child_is_not_guessed(client):
    headers = parent(client)
    alex, bea = add_child(client, headers), add_child(client, headers, "Bea")
    sync(client, pair(client, headers, alex), "alex")
    sync(client, pair(client, headers, bea), "alex")
    sync(client, pair(client, headers, alex), "alex")
    found = {}
    for device in client.get("/devices", headers=headers).json():
        [user] = client.get(f"/devices/{device['id']}/users", headers=headers).json()
        found.setdefault(device["child_id"], []).append(user["child_id"])
    assert found[bea] == [None]
    # Now the name is in doubt, so the parent is asked
    assert sorted(found[alex], key=str) == sorted([alex, None], key=str)


def test_other_families_do_not_affect_the_guess(client):
    theirs = parent(client, "b@test.com")
    sync(client, pair(client, theirs, add_child(client, theirs)), "alex")
    ours = parent(client)
    alex = add_child(client, ours)
    sync(client, pair(client, ours, alex), "alex")
    assert users(client, ours)[1]["alex"]["child_id"] == alex
