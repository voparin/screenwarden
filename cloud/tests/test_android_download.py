import pytest

from cloud.web import android


@pytest.fixture(autouse=True)
def empty_cache(monkeypatch):
    monkeypatch.setattr(android, "_cached", None)
    monkeypatch.setattr(android, "_fetched_at", 0.0)


def test_serves_the_app_and_caches_it(client, monkeypatch):
    calls = []
    monkeypatch.setattr(android, "_download", lambda: calls.append(1) or b"PK-app")
    for _ in range(2):
        r = client.get("/app")
        assert r.status_code == 200
        assert r.content == b"PK-app"
        assert r.headers["content-type"] == "application/vnd.android.package-archive"
        assert "screenwarden.apk" in r.headers["content-disposition"]
    assert len(calls) == 1


def test_says_so_when_github_is_down(client, monkeypatch):
    def fail():
        raise OSError("down")
    monkeypatch.setattr(android, "_download", fail)
    assert client.get("/app").status_code == 502


def test_keeps_the_old_copy_when_a_refresh_fails(client, monkeypatch):
    def fail():
        raise OSError("down")
    monkeypatch.setattr(android, "_download", fail)
    monkeypatch.setattr(android, "_cached", b"PK-old")
    monkeypatch.setattr(android, "_fetched_at", android.time.monotonic() - 10_000)
    assert client.get("/app").content == b"PK-old"
