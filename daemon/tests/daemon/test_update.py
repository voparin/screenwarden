import json
from types import SimpleNamespace

import pytest

from screenwarden import updater
from screenwarden.daemon import update
from screenwarden.daemon.update import Updates


@pytest.fixture
def started(tmp_path, monkeypatch):
    """The commands that would have been run."""
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(updater, "RESULT_FILE", tmp_path / "update.json")
    monkeypatch.setattr(updater, "VENV", tmp_path)
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update, "VERSION", "0.5.0")
    monkeypatch.setattr(update.subprocess, "run", run)
    return commands


def test_each_request_is_started_once(started):
    updates = Updates()
    updates.handle(None)
    assert started == []
    updates.handle({"id": "a", "version": "0.10.0"})
    updates.handle({"id": "a", "version": "0.10.0"})
    assert len(started) == 1
    assert started[0][0] == "systemd-run" and started[0][-2:] == ["a", "0.10.0"]
    assert updates.failed() is None

    updater.write_result("a", "failed", "no network")
    assert updates.failed() == {"id": "a", "error": "no network"}
    Updates().handle({"id": "a", "version": "0.10.0"})  # after a restart too
    assert len(started) == 1
    updates.handle({"id": "b", "version": "0.10.0"})
    assert len(started) == 2


@pytest.mark.parametrize("version", ["0.5.0", "0.4.9", "0.6.0.dev1", "--index-url=http://x", "1.0 evil"])
def test_only_newer_releases_are_installed(started, version):
    updates = Updates()
    updates.handle({"id": "a", "version": version})
    assert started == []
    assert updates.failed()["id"] == "a"


def test_a_start_that_fails_is_reported(started, monkeypatch):
    monkeypatch.setattr(update.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1, stderr="busy"))
    updates = Updates()
    updates.handle({"id": "a", "version": "0.6.0"})
    assert updates.failed()["id"] == "a"


@pytest.fixture
def venv(tmp_path, monkeypatch):
    venv = tmp_path / "screenwarden"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin/screenwarden").write_text(f"#!{venv}/bin/python\nold\n")
    (venv / "bin/python").symlink_to("/usr/bin/python3")
    monkeypatch.setattr(updater, "VENV", venv)
    monkeypatch.setattr(updater, "start", lambda: None)

    def pip(command, **kwargs):
        copy = venv.with_name("screenwarden.new")
        (copy / "bin/screenwarden").write_text(f"#!{copy}/bin/python\nnew\n")
        return SimpleNamespace(returncode=pip.returncode)

    pip.returncode = 0
    monkeypatch.setattr(updater.subprocess, "run", pip)
    return SimpleNamespace(path=venv, pip=pip)


def content(venv):
    assert [p.name for p in venv.path.parent.iterdir()] == ["screenwarden"], "something was left behind"
    return (venv.path / "bin/screenwarden").read_text()


def test_the_new_version_takes_the_place_of_the_old(venv, monkeypatch):
    monkeypatch.setattr(updater, "wait_until_works", lambda version: True)
    updater.update("0.6.0")
    assert content(venv) == f"#!{venv.path}/bin/python\nnew\n"


def test_a_version_that_does_not_start_is_taken_back(venv, monkeypatch):
    monkeypatch.setattr(updater, "wait_until_works", lambda version: False)
    with pytest.raises(updater.UpdateError):
        updater.update("0.6.0")
    assert content(venv).endswith("old\n")


def test_a_failed_download_changes_nothing(venv):
    venv.pip.returncode = 1
    with pytest.raises(updater.UpdateError):
        updater.update("0.6.0")
    assert content(venv).endswith("old\n")


def test_works_only_after_two_rounds_of_the_right_version(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    monkeypatch.setattr(updater, "STATUS_FILE", status)
    clock = [0.0]
    rounds = []

    def sleep(seconds):
        clock[0] += seconds
        if rounds and clock[0] >= rounds[0][0]:
            status.write_text(json.dumps(rounds.pop(0)[1]))

    monkeypatch.setattr(updater.time, "sleep", sleep)
    monkeypatch.setattr(updater.time, "monotonic", lambda: clock[0])
    rounds[:] = [(1, {"version": "0.5.0", "updated_at": 1}), (5, {"version": "0.6.0", "updated_at": 5}),
                 (35, {"version": "0.6.0", "updated_at": 35})]
    assert updater.wait_until_works("0.6.0") and clock[0] >= 35
    clock[0] = 0
    rounds[:] = [(1, {"version": "0.7.0", "updated_at": 40})]  # and then it crashed
    assert not updater.wait_until_works("0.7.0")
