import contextlib
import fcntl
import json
import os
import subprocess
import threading
import time
from http.client import BadStatusLine
from types import SimpleNamespace

import pytest

from screenwarden import updater
from screenwarden.daemon import update
from screenwarden.daemon.update import Updates


@pytest.fixture(autouse=True)
def files(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(updater, "REQUEST_FILE", data / "update-request.json")
    monkeypatch.setattr(updater, "RESULT_FILE", data / "update-result.json")
    monkeypatch.setattr(updater, "STATUS_FILE", data / "status.json")
    monkeypatch.setattr(updater, "LOCK_FILE", data / "update.lock")
    monkeypatch.setattr(update, "UPDATER_COPY", data / "updater.py")
    monkeypatch.setattr(update, "UNIT_FILE", data / "update.service")
    monkeypatch.setattr(update, "HOLD_FILE", data / "no-update")
    return data


# --- The daemon's part ---

@pytest.fixture
def systemctl(tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(updater, "VENV", tmp_path)
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path))
    monkeypatch.setattr(update, "VERSION", "0.5.0")
    monkeypatch.setattr(update, "_systemctl", lambda *args: commands.append(args))
    return commands


@contextlib.contextmanager
def installer():
    update.HOLD_FILE.touch()
    with open(updater.LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def finish(error=None):
    request = updater.read(updater.REQUEST_FILE)
    updater.write(updater.RESULT_FILE, {"id": request["id"], "error": error})
    updater.REQUEST_FILE.unlink()


def test_each_request_is_tried_once(systemctl, files):
    updates = Updates("http://s", "t")
    updates.handle(None)
    assert systemctl == [] and updates.proven_version() == "0.5.0"

    updates.handle({"id": "a", "version": "0.10.0"})
    assert systemctl[-1] == ("start", "--no-block", "screenwarden-update.service")
    request = updater.read(updater.REQUEST_FILE)
    assert time.time() - request.pop("asked_at") < 60
    assert request == {"id": "a", "version": "0.10.0", "server": "http://s", "token": "t"}
    assert str(files / "updater.py") in (files / "update.service").read_text()
    compile((files / "updater.py").read_text(), "updater.py", "exec")

    # Also when the parent asked again meanwhile, and in the new version's daemon
    started = systemctl.copy()
    systemctl.clear()
    for request in ("a", "b"):
        Updates("http://s").handle({"id": request, "version": "0.10.0"})
    assert set(systemctl) == {("start", "--no-block", "screenwarden-update.service")}
    assert updater.read(updater.REQUEST_FILE)["id"] == "a"
    systemctl.clear()
    assert Updates("http://s").proven_version() is None and updates.failed() is None

    finish(error="no network")
    assert updates.failed() == {"id": "a", "error": "no network"}
    assert updates.proven_version() == "0.5.0"
    updates.handle({"id": "a", "version": "0.10.0"})
    assert systemctl == []
    with installer():
        updates.handle({"id": "b", "version": "0.10.0"})
        assert systemctl == [] and not updates.running()
        update.UNIT_FILE.unlink()
    updates.handle({"id": "b", "version": "0.10.0"})
    assert systemctl == [], "it may be just before the lock"
    # It was killed, so its file is still there
    os.utime(update.HOLD_FILE, (time.time() - 700,) * 2)
    updates.handle({"id": "b", "version": "0.10.0"})
    assert systemctl == started
    finish()
    assert updates.failed() is None


@pytest.mark.parametrize("version", ["0.5.0", "0.4.9", "0.6.0.dev1", "--index-url=http://x", "1.0 evil"])
def test_only_newer_releases_are_installed(systemctl, version):
    Updates("http://s").handle({"id": "a", "version": version})
    assert systemctl == []
    assert Updates("http://s").failed() == {"id": "a", "error": "not a newer version"}


def test_an_unsure_start_is_not_a_failure(systemctl, monkeypatch):
    def slow(*args):
        if args[0] == "start":
            raise update.subprocess.TimeoutExpired("systemctl", 30)

    monkeypatch.setattr(update, "_systemctl", slow)
    Updates("http://s").handle({"id": "a", "version": "0.6.0"})
    assert Updates("http://s").running() and Updates("http://s").failed() is None


def test_gives_way_to_an_installer_that_just_started(systemctl, monkeypatch, files):
    with contextlib.ExitStack() as stack:
        monkeypatch.setattr(update, "_systemctl",
                            lambda *args: update.HOLD_FILE.exists() or stack.enter_context(installer()))
        Updates("http://s").handle({"id": "a", "version": "0.6.0"})
        assert not Updates("http://s").running() and updater.read(updater.RESULT_FILE) == {}


def test_a_request_without_its_unit_is_made_again(systemctl):
    Updates("http://s").handle({"id": "a", "version": "0.6.0"})
    update.UNIT_FILE.unlink()
    Updates("http://s").handle({"id": "b", "version": "0.6.0"})
    assert updater.read(updater.REQUEST_FILE)["id"] == "b" and update.UNIT_FILE.exists()


def test_a_slow_start_holds_nobody_up(systemctl, monkeypatch):
    go_on = threading.Event()
    calls = []
    monkeypatch.setattr(update, "_systemctl", lambda *args: calls.append(args) or go_on.wait(20))
    updates = Updates("http://s")
    for _ in range(3):
        updates.handle_soon({"id": "a", "version": "0.6.0"})
    assert len(calls) <= 1 and not updates.running()
    go_on.set()
    updates._thread.join(20)
    assert updates.running() and len(calls) == 3


def test_every_failed_start_is_reported(systemctl, monkeypatch, tmp_path):
    def broken(*args):
        raise FileNotFoundError("systemctl")

    monkeypatch.setattr(update, "_systemctl", broken)
    Updates("http://s").handle({"id": "a", "version": "0.6.0"})
    assert Updates("http://s").failed() == {"id": "a", "error": "the update could not be started"}
    assert not Updates("http://s").running()

    monkeypatch.setattr(updater, "VENV", tmp_path / "missing")
    Updates("http://s").handle({"id": "b", "version": "0.6.0"})
    assert Updates("http://s").failed() == {"id": "b", "error": "not installed with the installer"}


# --- The updater itself ---

class PowerCut(BaseException):
    pass


@pytest.fixture
def venv(tmp_path, monkeypatch):
    opt = tmp_path / "opt"
    path = opt / "screenwarden"
    (path / "bin").mkdir(parents=True)
    (path / "bin/screenwarden").write_text(f"#!{path}/bin/python\nold\n")
    (path / "bin/python").symlink_to("/usr/bin/python3")
    monkeypatch.setattr(updater, "VENV", path)
    monkeypatch.setattr(updater, "start", lambda: None)
    fake = SimpleNamespace(path=path, opt=opt, pip_code=0, version="0.5.0")

    def pip(command, **kwargs):
        copy = path.with_name("screenwarden.new")
        (copy / "bin/screenwarden").write_text(f"#!{copy}/bin/python\nnew\n")
        return SimpleNamespace(returncode=fake.pip_code)

    def content():
        assert [p.name for p in opt.iterdir()] == ["screenwarden"], "something was left behind"
        return (path / "bin/screenwarden").read_text()

    fake.content = content
    monkeypatch.setattr(updater.subprocess, "run", pip)
    fake.works = True

    fake.old_works = True

    def check(version, server, token=None):
        text = (path / "bin/screenwarden").read_text()
        if version == "0.5.0":
            assert "old" in text and not server
            if not fake.old_works:
                raise updater.UpdateError("the new version did not start")
            return
        assert "new" in text and server == "http://s"
        if not fake.works:
            raise updater.UpdateError("the new version did not start")

    monkeypatch.setattr(updater, "check", check)
    monkeypatch.setattr(updater, "installed", lambda: fake.version)
    monkeypatch.setattr(updater, "refuses", lambda server: True)
    updater.write(updater.REQUEST_FILE, {"id": "a", "version": "0.6.0", "server": "http://s", "asked_at": time.time()})
    return fake


def outcome():
    assert not updater.REQUEST_FILE.exists()
    return updater.read(updater.RESULT_FILE)


def test_the_new_version_takes_the_place_of_the_old(venv):
    updater.main()
    assert outcome() == {"id": "a", "error": None}
    assert venv.content() == f"#!{venv.path}/bin/python\nnew\n"
    updater.main()  # nothing to do


@pytest.mark.parametrize("error", [None, "the new version did not start"])
def test_what_is_installed_already_is_only_started(venv, monkeypatch, error):
    started = []

    def check(version, server, token=None):
        assert (version, server) == ("0.7.0", "http://s") and started
        if error:
            raise updater.UpdateError(error)

    monkeypatch.setattr(updater, "check", check)
    monkeypatch.setattr(updater, "start", lambda: started.append(1))
    venv.version = "0.7.0"
    updater.main()
    assert outcome() == {"id": "a", "error": error and "the installed version does not work"}
    assert venv.content().endswith("old\n")


def test_only_the_result_is_written_again_while_the_disk_is_full(venv, monkeypatch):
    real, tries = updater.write, []

    def write(path, data):
        if path == updater.RESULT_FILE:
            tries.append(path)
            if len(tries) < 4:
                raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(updater, "write", write)
    monkeypatch.setattr(updater.time, "sleep", lambda seconds: None)
    updater.main()
    assert outcome()["error"] is None and len(tries) == 4


def test_an_unreadable_request_is_dropped(venv):
    updater.REQUEST_FILE.write_text("")
    updater.main()
    assert not updater.REQUEST_FILE.exists() and venv.content().endswith("old\n")


def test_waits_for_the_network_before_it_downloads(venv, monkeypatch):
    online = iter([False, False, True])
    waits = []
    monkeypatch.setattr(updater, "refuses", lambda server: next(online))
    monkeypatch.setattr(updater.time, "sleep", waits.append)
    updater.main()
    assert outcome()["error"] is None and len(waits) == 2


def test_asks_again_what_to_install_after_a_long_time(venv):
    request = updater.read(updater.REQUEST_FILE)
    updater.write(updater.REQUEST_FILE, {**request, "asked_at": time.time() - 4000})
    updater.main()
    assert outcome() == {} and venv.content().endswith("old\n")


def test_a_version_that_does_not_work_is_taken_back(venv):
    venv.works = False
    updater.main()
    assert outcome() == {"id": "a", "error": "the new version did not start"}
    assert venv.content().endswith("old\n")


def test_a_failed_download_changes_nothing(venv):
    venv.pip_code = 1
    updater.main()
    assert "could not be downloaded" in outcome()["error"]
    assert venv.content().endswith("old\n")


@pytest.mark.parametrize("good", [True, False])
def test_finishes_after_a_power_cut_at_any_point(venv, monkeypatch, good):
    """Cuts the power at the 1st, 2nd, ... step that changes something, until none is left."""
    venv.works = good
    steps = SimpleNamespace(left=None)

    def cut(real):
        def step(*args, **kwargs):
            if steps.left is not None:
                if steps.left == 0:
                    steps.left = None
                    raise PowerCut
                steps.left -= 1
            return real(*args, **kwargs)
        return step

    for owner, name in ((updater.Path, "rename"), (updater.Path, "unlink"), (updater.os, "replace"),
                        (updater.shutil, "rmtree"), (updater.shutil, "copytree"), (updater, "start"),
                        (updater.subprocess, "run")):
        monkeypatch.setattr(owner, name, cut(getattr(owner, name)))

    at, cuts = 0, 0
    while True:
        (venv.path / "bin/screenwarden").write_text(f"#!{venv.path}/bin/python\nold\n")
        updater.RESULT_FILE.unlink(missing_ok=True)
        updater.write(updater.REQUEST_FILE, {"id": "a", "version": "0.6.0", "server": "http://s", "asked_at": time.time()})
        steps.left = at
        try:
            updater.main()
            break  # went through without reaching this step
        except PowerCut:
            cuts += 1
        assert venv.path.exists() or (venv.opt / "screenwarden.old").exists()
        updater.main()
        assert outcome()["error"] == (None if good else "the new version did not start")
        assert venv.content().endswith("new\n" if good else "old\n"), f"cut at step {at}"
        at += 1
    steps.left = None
    assert cuts >= 8


def test_the_old_version_has_to_run_again_before_it_is_over(venv):
    venv.works = venv.old_works = False
    with pytest.raises(SystemExit):
        updater.main()
    assert updater.REQUEST_FILE.exists() and not updater.RESULT_FILE.exists()
    venv.old_works = True
    updater.main()
    assert outcome()["error"] == "the new version did not start"
    assert venv.content().endswith("old\n")


def test_a_full_disk_is_reported(venv, monkeypatch):
    real = updater.write

    def write(path, data):
        if (venv.opt / "screenwarden.new").exists():
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(updater, "write", write)
    updater.main()
    assert outcome()["error"] == "OSError"
    assert venv.content().endswith("old\n")


@pytest.mark.parametrize("good", [True, False])
def test_a_disk_that_fills_up_later_does_not_stop_it(venv, monkeypatch, good):
    venv.works = good
    real = updater.write

    def write(path, data):
        if (venv.opt / "screenwarden.old").exists():
            raise OSError(28, "No space left on device")
        real(path, data)

    monkeypatch.setattr(updater, "write", write)
    updater.main()
    assert outcome()["error"] == (None if good else "the new version did not start")
    assert venv.content().endswith("new\n" if good else "old\n")


@pytest.mark.parametrize("answer, healthy", [(401, True), (500, False), (503, False), (429, False), (200, False),
                                             (OSError("no network"), False), (BadStatusLine("x"), False)])
def test_only_a_server_that_can_sync_counts(monkeypatch, answer, healthy):
    def urlopen(request, timeout):
        assert request.full_url == "http://s/sync" and timeout == 5
        if isinstance(answer, Exception):
            raise answer
        if answer != 200:
            raise updater.urllib.error.HTTPError(request.full_url, answer, "", {}, None)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(updater.urllib.request, "urlopen", urlopen)
    assert updater.refuses("http://s/") is healthy


def test_the_child_cannot_take_the_lock(venv):
    updater.main()
    assert updater.LOCK_FILE.stat().st_mode & 0o777 == 0o600


def test_a_failed_way_back_keeps_the_old_version_and_is_repeated(venv, monkeypatch):
    venv.works = False
    real = updater.replace_with

    def stuck(replacement, aside):
        if aside.name.endswith("broken"):
            raise OSError("busy")
        real(replacement, aside)

    monkeypatch.setattr(updater, "replace_with", stuck)
    with pytest.raises(SystemExit):
        updater.main()
    assert (venv.opt / "screenwarden.old").exists() and updater.REQUEST_FILE.exists()
    monkeypatch.setattr(updater, "replace_with", real)
    updater.main()
    assert outcome()["error"] and venv.content().endswith("old\n")


def test_check_wants_two_rounds_of_one_process_and_the_server(monkeypatch):
    clock = [0.0]
    rounds = []

    def sleep(seconds):
        clock[0] += seconds
        while rounds and clock[0] >= rounds[0][0]:
            updater.STATUS_FILE.write_text(json.dumps(rounds.pop(0)[1]))

    def run(*statuses, server=None, online_from=0, probe_takes=0, token=None, **more):
        """What is wrong with (when, version, pid, cloud_ok_at) statuses."""
        updater.STATUS_FILE.unlink(missing_ok=True)
        clock[0] = 0

        def refuses(server, token="none"):
            sleep(probe_takes)
            return clock[0] >= online_from and token in ("none", "old")

        monkeypatch.setattr(updater, "refuses", refuses)
        # The computer's own clock runs backwards here
        rounds[:] = [(at, {"version": v, "pid": pid, "updated_at": 50000 - at, "cloud_ok_at": ok, **more})
                     for at, v, pid, ok in statuses]
        try:
            updater.check("0.6.0", server, token)
        except updater.UpdateError as e:
            return str(e)

    monkeypatch.setattr(updater.time, "sleep", sleep)
    monkeypatch.setattr(updater.time, "monotonic", lambda: clock[0])
    no_start, no_server = "the new version did not start", "the new version did not reach the server"
    good = [(35, "0.6.0", 2, None), (65, "0.6.0", 2, None)]
    alive = [(at, "0.6.0", 2, None) for at in range(35, 21000, 30)]
    assert run((1, "0.5.0", 1, 9), (31, "0.5.0", 1, 9), *good) is None
    assert run((5, "0.6.0", 2, 9)) == no_start
    assert run(*[(pid * 10, "0.6.0", pid, 9) for pid in range(1, 40)]) == no_start, "it keeps crashing"
    assert run(*alive, server="x") == no_server
    assert run(*alive, server="x", token="good") == no_server, "it cannot sign in, and the old one could"
    assert run(*alive, server="x", token="old") is None, "disconnected, so nobody can"
    assert run(*good, (95, "0.6.0", 2, 9), server="x") is None
    assert run(*alive[:9], (305, "0.6.0", 2, 9), server="x", limits_work=False) == no_start
    assert run(*good, limits_work=False) is None, "the way back"
    # Hours without internet are not its fault
    assert run(*alive[:600], (18030, "0.6.0", 2, 9), server="x", online_from=18000) is None
    assert run(*alive, server="x", online_from=18000) == no_server
    assert run(*alive[:600], (18030, "0.6.0", 2, 9), server="x", online_from=18000, probe_takes=150) is None
    # But then it has to stay alive
    assert run(*good, server="x", online_from=18000, probe_takes=150) == no_start and clock[0] < 3600
    assert run(*good, server="x", online_from=18000) == no_start and clock[0] < 200
    crashing = [(40 * n + r, "0.6.0", n, None) for n in range(1, 500) for r in (0, 30)]
    assert run(*crashing, server="x", online_from=18000) == no_start and clock[0] < 400


def test_the_warning_ends_once_the_version_works():
    updates = Updates("http://s")
    for error, left in ((updater.INSTALLED_IS_BROKEN, None), ("no network", "no network")):
        updater.write(updater.RESULT_FILE, {"id": "a", "error": error})
        updates.works()
        assert updater.read(updater.RESULT_FILE) == {"id": "a", "error": left}


@pytest.mark.parametrize("old_installs", [True, False])
def test_an_installation_that_fails_is_a_failed_update(venv, monkeypatch, old_installs):
    """On the way back there is room again before anything restarts."""
    done = []

    def start():
        new = "new" in (venv.path / "bin/screenwarden").read_text()
        done.append("new" if new else "old")
        assert new or not (venv.opt / "screenwarden.broken").exists()
        if new or not old_installs:
            raise updater.UpdateError("the new version did not start")

    monkeypatch.setattr(updater, "start", start)
    monkeypatch.setattr(updater, "restart", lambda: done.append("restart"))
    updater.main()
    assert done == ["new", "old"] + ([] if old_installs else ["restart"])
    assert outcome()["error"] == "the new version did not start"
    assert venv.content().endswith("old\n")


def test_a_slow_installation_is_left_to_the_check(monkeypatch):
    def run(command, timeout, **_):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(updater.subprocess, "run", run)
    updater.start()


def test_start_tells_if_the_installation_failed(monkeypatch):
    def run(command, check, **_):
        assert check
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(updater.subprocess, "run", run)
    with pytest.raises(updater.UpdateError):
        updater.start()
    updater.restart()
