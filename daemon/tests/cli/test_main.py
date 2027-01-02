import hashlib
import subprocess
from importlib.metadata import version
from pathlib import Path

import pytest
import yaml

from screenwarden.cli import main as cli
from screenwarden.daemon.cloud_sync import CloudSync


def test_version_flag(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["screenwarden", "--version"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == version("screenwarden")


def test_service_uses_daemon_from_the_same_environment(tmp_path, monkeypatch):
    (tmp_path / "screenwarden-daemon").touch()
    monkeypatch.setattr("sys.executable", str(tmp_path / "python3"))
    assert cli._daemon_path() == str(tmp_path / "screenwarden-daemon")



@pytest.fixture
def computer(tmp_path, monkeypatch):
    """A fake computer: who has an account, who is an admin, what the cloud says."""
    class Computer:
        accounts = {"parent": True, "alex": False}  # name -> is admin
        config = tmp_path / "etc" / "config.yaml"
        registered, trays = [], []
        register_error = None
        status = {"cloud_ok_at": 1.0}

        def install(self, *argv):
            monkeypatch.setattr("sys.argv", ["screenwarden", "install", *argv])
            cli.main()
            return yaml.safe_load(self.config.read_text())

    c = Computer()
    c.registered, c.trays = [], []

    def register(self, code, name):
        if c.register_error:
            raise RuntimeError(c.register_error)
        c.registered.append(code)
        return "token-" + code

    def wait(since, paired):
        users = yaml.safe_load(c.config.read_text())["users"]
        return c.status and {**c.status, "users": users}

    monkeypatch.setattr(cli, "CONFIG_DIR", c.config.parent)
    monkeypatch.setattr(cli, "CONFIG_FILE", c.config)
    monkeypatch.setattr(cli, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "_user_exists", lambda name: name in c.accounts)
    monkeypatch.setattr(cli, "_is_admin", lambda name: c.accounts.get(name, False))
    monkeypatch.setattr(cli, "_child_candidates", lambda: [n for n, admin in c.accounts.items() if not admin])
    monkeypatch.setattr(cli, "_start_service", lambda: None)
    monkeypatch.setattr(cli, "TRAY_AUTOSTART", tmp_path / "autostart" / "tray.desktop")
    monkeypatch.setattr(cli, "_wait_for_status", wait)
    monkeypatch.setattr(cli, "_start_trays", lambda children: c.trays.append(children))
    monkeypatch.setattr(CloudSync, "register", register)
    return c


def test_install_with_a_code_needs_no_answers(computer, capsys):
    config = computer.install("SW-ABC123")
    assert list(config["users"]) == ["alex"]
    assert config["cloud"]["device_token"] == "token-SW-ABC123"
    assert config["dashboard"]["enabled"] is False
    assert computer.config.stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert "Watching alex, limit 120" in out
    assert out.strip().endswith("Done.")


def old_config(computer, user):
    computer.config.parent.mkdir()
    computer.config.write_text(yaml.dump({
        "cloud": {"api_url": "https://x", "device_token": "old"},
        "dashboard": {"port": 8080, "password_hash": "h"},
        "users": {user: {"daily_limit_minutes": 45, "warning_minutes": 1, "grace_minutes": 2}},
    }))


def test_update_without_a_code_changes_no_settings(computer):
    old_config(computer, "alex")
    before = yaml.safe_load(computer.config.read_text())
    assert computer.install() == before
    assert computer.registered == []


def test_pairing_replaces_an_admin_limited_by_mistake(computer):
    old_config(computer, "parent")
    config = computer.install("SW-ABC123")
    assert config["users"] == {"alex": {"daily_limit_minutes": 45, "warning_minutes": 1, "grace_minutes": 2}}
    assert config["dashboard"]["enabled"] is False


def test_update_only_warns_about_a_limited_admin(computer, capsys):
    old_config(computer, "parent")
    assert list(computer.install()["users"]) == ["parent"]
    assert "--child NAME" in capsys.readouterr().out


@pytest.mark.parametrize("accounts, message", [
    ({"parent": True}, "Create a normal account"),
    ({"alex": False, "bea": False}, "alex, bea"),
])
def test_stops_before_changing_anything_when_the_child_is_unclear(computer, accounts, message):
    computer.accounts = accounts
    with pytest.raises(SystemExit) as exc:
        computer.install("SW-ABC123")
    assert message in exc.value.code
    assert computer.registered == []
    assert not computer.config.exists()


def test_child_can_be_named(computer):
    computer.accounts = {"alex": False, "bea": False}
    assert list(computer.install("--child", "bea")["users"]) == ["bea"]
    with pytest.raises(SystemExit, match="no user 'nobody'"):
        computer.install("--child", "nobody")


def test_a_bad_code_still_leaves_a_working_limit(computer, capsys):
    computer.register_error = "expired"
    with pytest.raises(SystemExit) as exc:
        computer.install("SW-ABC123")
    assert exc.value.code == 1
    assert list(yaml.safe_load(computer.config.read_text())["users"]) == ["alex"]
    assert "expired" in capsys.readouterr().out


@pytest.mark.parametrize("status, message", [
    (None, "did not start"),
    ({"cloud_ok_at": None}, "did not answer yet"),
    ({"cloud_ok_at": 1.0, "limits_work": False}, "Is the disk full?"),
])
def test_does_not_claim_success_when_something_is_down(computer, capsys, status, message):
    computer.status = status
    computer.install("SW-ABC123")
    out = capsys.readouterr().out
    assert message in out
    assert "Done." not in out


def test_dashboard_can_be_turned_on_with_a_password(computer, monkeypatch):
    computer.install("SW-ABC123")
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "secret")
    monkeypatch.setattr("sys.argv", ["screenwarden", "dashboard", "on"])
    cli.main()
    dashboard = yaml.safe_load(computer.config.read_text())["dashboard"]
    assert dashboard["enabled"] is True
    assert dashboard["password_hash"] == hashlib.sha256(b"secret").hexdigest()


def test_tray_starts_at_login_on_a_desktop(computer):
    cli.TRAY_AUTOSTART.parent.mkdir()
    computer.install("SW-ABC123")
    assert computer.trays == [["alex"]]
    entry = cli.TRAY_AUTOSTART.read_text()
    program = entry.split("Exec=/usr/bin/python3 -I ")[1].splitlines()[0]
    icon = entry.split("Icon=")[1].splitlines()[0]
    assert Path(program).is_file() and Path(icon).is_file()


def test_pairing_again_forgets_the_earlier_limits(computer):
    cli.DATA_DIR.mkdir()
    limits = cli.DATA_DIR / "cloud-limits.json"
    limits.write_text("{}")
    computer.install()
    assert limits.exists()
    computer.install("SW-ABC123")
    assert not limits.exists()


@pytest.fixture
def desktops(monkeypatch):
    """Answers the commands that start the tray icons."""
    class Desktops:
        sessions = {
            "1": "Name=parent\nType=wayland\nClass=user\nState=online\n",
            "2": "Name=alex\nType=x11\nClass=user\nState=active\n",
            "3": "Name=guest\nType=wayland\nClass=user\nState=online\n",
            "4": "Name=gdm\nType=wayland\nClass=greeter\nState=online\n",
            "5": "Name=alex\nType=tty\nClass=user\nState=active\n",
        }
        packages, started, watcher = 0, 0, "org.kde.StatusNotifierWatcher"

        def run(self, command, **kwargs):
            code, out = 0, ""
            if command[:2] == ["loginctl", "list-sessions"]:
                out = "".join(f"{i} 1000 x seat0\n" for i in self.sessions)
            elif command[:2] == ["loginctl", "show-session"]:
                out = self.sessions[command[2]]
            elif command[0] == "/usr/bin/python3":
                code = self.packages
            elif "is-active" in command:
                code = self.started
            elif "busctl" in command:
                out = self.watcher
            return subprocess.CompletedProcess(command, code, stdout=out, stderr="")

    d = Desktops()
    monkeypatch.setattr(cli.subprocess, "run", d.run)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    monkeypatch.setattr(cli.pwd, "getpwnam", lambda name: type("U", (), {"pw_uid": 1000}))
    monkeypatch.setattr(cli, "_is_admin", lambda name: name == "parent")
    return d


def test_starts_the_icon_for_the_child_and_admins_who_are_logged_in(desktops, capsys):
    cli._start_trays(["alex"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["[ok] Tray icon started for alex", "[ok] Tray icon started for parent"]
    assert not any("guest" in line or "gdm" in line for line in lines)


@pytest.mark.parametrize("change, text", [
    ({"packages": 1}, "packages are missing"),
    ({"started": 3}, "log out and in again"),
    ({"watcher": ""}, "AppIndicator extension"),
])
def test_says_why_there_is_no_icon(desktops, capsys, change, text):
    for name, value in change.items():
        setattr(desktops, name, value)
    cli._start_trays(["alex"])
    out = capsys.readouterr().out
    assert text in out and "[ok]" not in out


def test_says_what_it_is_waiting_for(tmp_path, monkeypatch, capsys):
    clock = [0.0]
    monkeypatch.setattr(cli.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(cli.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    monkeypatch.setattr(cli, "STATUS_FILE", tmp_path / "status.json")
    assert cli._wait_for_status(0, paired=True) is None
    assert "waiting for the service (10 of" in capsys.readouterr().out
    clock[0] = 0.0
    cli.STATUS_FILE.write_text('{"updated_at": 1, "cloud_ok_at": null, "users": {}}')
    assert cli._wait_for_status(0, paired=True)["updated_at"] == 1
    assert "server, which may be waking up (10 of" in capsys.readouterr().out


def test_no_system_python_only_means_no_icon(desktops, capsys, monkeypatch):
    def run(command, **kwargs):
        raise FileNotFoundError(command[0])
    monkeypatch.setattr(cli.subprocess, "run", run)
    cli._start_trays(["alex"])
    assert "packages are missing" in capsys.readouterr().out


def test_a_file_that_cannot_be_written_stays_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "screenwarden.service"
    cli._write(path, "old")
    with monkeypatch.context() as m:
        m.setattr(cli.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("full")))
        with pytest.raises(OSError):
            cli._write(path, "new")
    assert path.read_text() == "old" and list(tmp_path.iterdir()) == [path]
    assert path.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("step, error", [
    ("_install_tray", OSError("read-only")),
    ("_start_trays", OSError("read-only")),
    ("_start_trays", UnicodeDecodeError("utf-8", b"\xc3", 0, 1, "read-only")),
])
def test_a_problem_with_the_icon_does_not_fail_the_installation(computer, monkeypatch, capsys, step, error):
    def fail(*_):
        raise error

    monkeypatch.setattr(cli, "_install_tray", lambda: True)
    monkeypatch.setattr(cli, step, fail)
    computer.install("SW-ABC123")
    out = capsys.readouterr().out
    assert "read-only" in out and out.strip().endswith("Done.")
