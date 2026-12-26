import hashlib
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
        registered = []
        register_error = None
        status = {"cloud_ok_at": 1.0}

        def install(self, *argv):
            monkeypatch.setattr("sys.argv", ["screenwarden", "install", *argv])
            cli.main()
            return yaml.safe_load(self.config.read_text())

    c = Computer()
    c.registered = []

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
