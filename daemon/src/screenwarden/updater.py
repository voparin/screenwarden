"""Updates screenwarden when the parent asks for it on the parent page.

The daemon starts this file apart from itself, with the system's Python, because
the update replaces the daemon's own environment and restarts it. So: standard
library only, and nothing from this package.

The new version is prepared in a copy, next to the running one, and then the two
are swapped. If the new one does not start to work, the old one comes back.

Usage: updater.py ID VERSION   (root)
"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VENV = Path("/opt/screenwarden")
STATUS_FILE = Path("/run/screenwarden/status.json")
RESULT_FILE = Path("/var/lib/screenwarden/update.json")
# The daemon writes its status twice a minute
START_TIMEOUT_SECONDS = 90


class UpdateError(Exception):
    """Its text is shown to the parent."""


def write_result(update_id: str, state: str, error: str | None = None):
    new = RESULT_FILE.with_name(RESULT_FILE.name + ".new")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"id": update_id, "state": state, "error": error}, f)
    os.replace(new, RESULT_FILE)


def prepare(new: Path, version: str):
    """A copy of the environment with the new version in it."""
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(VENV, new, symlinks=True)
    try:
        pip = subprocess.run(
            [new / "bin/python", "-I", "-m", "pip", "--isolated", "install", "--disable-pip-version-check",
             "--no-input", f"screenwarden=={version}"],
            cwd="/", timeout=900)
    except subprocess.TimeoutExpired:
        raise UpdateError("the download took too long")
    if pip.returncode != 0:
        raise UpdateError("the new version could not be downloaded or installed")
    # pip wrote the copy's own place into the commands
    for command in (new / "bin").iterdir():
        if command.is_symlink() or not command.is_file():
            continue
        content = command.read_bytes()
        if content.startswith(b"#!") and bytes(new) in content:
            command.write_bytes(content.replace(bytes(new), bytes(VENV)))


def swap(new: Path, old: Path):
    shutil.rmtree(old, ignore_errors=True)
    VENV.rename(old)
    try:
        new.rename(VENV)
    except OSError:
        old.rename(VENV)
        raise


def start():
    """Renews the service and the tray icon, and restarts both."""
    try:
        subprocess.run([VENV / "bin/screenwarden", "install"], cwd="/", stdin=subprocess.DEVNULL, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"screenwarden install: {e}", flush=True)


def wait_until_works(version: str) -> bool:
    """True once this version went through its loop twice, so it does not just crash later."""
    first = None
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            status = json.loads(STATUS_FILE.read_text())
            if status.get("version") == version:
                first = first or status["updated_at"]
                if status["updated_at"] > first:
                    return True
        except (OSError, ValueError, KeyError):
            pass
        time.sleep(1)
    return False


def update(version: str):
    new, old = (VENV.with_name(VENV.name + suffix) for suffix in (".new", ".old"))
    try:
        prepare(new, version)
        swap(new, old)
        start()
        if not wait_until_works(version):
            broken = VENV.with_name(VENV.name + ".broken")
            swap(old, broken)
            shutil.rmtree(broken, ignore_errors=True)
            start()
            raise UpdateError("the new version did not start")
    finally:
        shutil.rmtree(new, ignore_errors=True)
        if VENV.exists():
            shutil.rmtree(old, ignore_errors=True)


def main():
    update_id, version = sys.argv[1:]
    print(f"Updating to {version}", flush=True)
    try:
        update(version)
    except Exception as e:
        print(f"Update failed: {e!r}", flush=True)
        write_result(update_id, "failed", str(e) if isinstance(e, UpdateError) else type(e).__name__)
        sys.exit(1)
    write_result(update_id, "done")
    print("Updated", flush=True)


if __name__ == "__main__":
    main()
