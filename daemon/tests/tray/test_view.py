import json

import pytest

from screenwarden.tray.view import build_view, duration, read_statuses


def status(**changes):
    return {"updated_at": 1000, "state": "OK", "used_seconds": 600, "remaining_seconds": 4800,
            "until_lock_seconds": 5100, "parent_page": "https://parents", **changes}


def test_child_sees_only_their_own_time():
    view = build_view({"alex": status()}, "alex", now=1010)
    assert (view.icon, view.label) == ("ok", "1:20")
    assert view.lines == ["Mára maradt: 1 óra 20 perc", "Ma eddig: 10 perc"]
    assert view.parent_page is None


def test_parent_sees_every_child_and_the_parent_page():
    view = build_view({"alex": status(), "bea": status(state="LOCKED")}, "mum", now=1010)
    assert "alex" in view.lines and "bea" in view.lines
    assert "    Lejárt a mai idő" in view.lines
    assert view.parent_page == "https://parents"


@pytest.mark.parametrize("state, icon, text", [
    ("WARNING", "warning", "Mára maradt: 1 óra 20 perc"),
    ("GRACE", "warning", "Lejárt az idő, zárolás 1 óra 25 perc múlva"),
    ("LOCKED", "locked", "Lejárt a mai idő"),
])
def test_states(state, icon, text):
    view = build_view({"alex": status(state=state)}, "alex", now=1010)
    assert (view.icon, view.lines[0]) == (icon, text)


def test_says_when_the_service_stopped():
    assert build_view({"alex": status()}, "alex", now=2000).icon == "off"


def test_nothing_for_uninvolved_users(tmp_path):
    assert build_view(read_statuses(tmp_path / "missing", "guest"), "guest") is None


def test_reads_what_the_user_may_see(tmp_path):
    (tmp_path / "admin").mkdir()
    (tmp_path / "alex.json").write_text(json.dumps(status()))
    assert list(read_statuses(tmp_path, "alex")) == ["alex"]
    assert read_statuses(tmp_path, "bea") == {}
    (tmp_path / "admin" / "alex.json").write_text(json.dumps(status()))
    (tmp_path / "admin" / "bea.json").write_text("half a fi")
    assert list(read_statuses(tmp_path, "mum")) == ["alex"]


def test_duration():
    assert [duration(s) for s in (0, 1, 3600)] == ["0 perc", "1 perc", "1 óra 0 perc"]


def test_child_sees_what_the_parent_sees():
    view = build_view({"alex": status(apps=[{"name": "Firefox", "seconds": 90}])}, "alex", now=1010)
    assert view.lines[2:] == ["Ma futott (a szülőd is látja):", "    Firefox: 2 perc"]


def test_version_for_all_and_the_newer_one_for_parents():
    both = status(version="0.6.1", newer_version="0.7.0")
    child, parent = (build_view({"alex": both}, me, now=1010) for me in ("alex", "mum"))
    assert (child.version, child.newer_version) == ("0.6.1", None)
    assert (parent.version, parent.newer_version) == ("0.6.1", "0.7.0")
