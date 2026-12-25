from importlib.metadata import version

import pytest

from screenwarden.cli import main as cli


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
