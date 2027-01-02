"""Updates screenwarden when the parent asks for it on the parent page.

Runs apart from the daemon, from a copy outside the environment and with the
system's Python, because it replaces that environment and restarts the daemon. So:
standard library only, and nothing from this package. See daemon/update.py.

The new version is prepared in a copy, next to the running one, and then the two are
swapped. If the new one does not work, the old one comes back. The request file says
how far this got, so that it is finished after a power cut too: systemd starts this
again at boot for as long as that file exists.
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
REQUEST_FILE = Path("/var/lib/screenwarden/update-request.json")
RESULT_FILE = Path("/var/lib/screenwarden/update-result.json")
# The daemon writes its status twice a minute
START_TIMEOUT_SECONDS = 90
# The free server may have to wake up first
CLOUD_TIMEOUT_SECONDS = 300


class UpdateError(Exception):
    """Its text is shown to the parent, translated in app.js."""


def beside(suffix: str) -> Path:
    return VENV.with_name(f"{VENV.name}.{suffix}")


def write_text(path: Path, text: str, mode: int = 0o600):
    """All of it or nothing, also when the power goes."""
    new = path.with_name(path.name + ".new")
    fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(new, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write(path: Path, data: dict):
    write_text(path, json.dumps(data))


def read(path: Path) -> dict:
    """Empty if there is none."""
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remove(path: Path):
    if path.exists():
        shutil.rmtree(path)


def prepare(version: str):
    """A copy of the environment with the new version in it."""
    new = beside("new")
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
    os.sync()


def replace_with(replacement: Path, aside: Path):
    """Can be repeated after it was interrupted anywhere."""
    if replacement.exists():
        if VENV.exists():
            remove(aside)
            VENV.rename(aside)
        replacement.rename(VENV)


def start():
    """Renews the service and the tray icon, and restarts both."""
    try:
        subprocess.run([VENV / "bin/screenwarden", "install"], cwd="/", stdin=subprocess.DEVNULL, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"screenwarden install: {e}", flush=True)


def check(version: str, cloud: bool):
    """Returns once one process of this version went through its loop twice, and reached the cloud if asked."""
    first = None
    looped = False
    started = time.monotonic()
    while time.monotonic() - started < (CLOUD_TIMEOUT_SECONDS if looped else START_TIMEOUT_SECONDS):
        status = read(STATUS_FILE)
        if status.get("version") == version and "pid" in status and "updated_at" in status:
            if first is None or first["pid"] != status["pid"]:
                first, looped = status, False
            # Not "later": the clock may be set back meanwhile
            elif status["updated_at"] != first["updated_at"]:
                looped = True
            if looped and (status.get("cloud_ok_at") or not cloud):
                return
        time.sleep(1)
    # Without the cloud the parent could not even send the next update
    raise UpdateError("the new version did not reach the server" if looped else "the new version did not start")


def run(request: dict):
    """Ends with the new version, or with the old one and an UpdateError."""
    version = request["version"]

    def phase(name: str):
        request["phase"] = name
        write(REQUEST_FILE, request)

    if request.get("phase", "prepare") == "prepare":
        try:
            for leftover in ("new", "old", "broken"):
                remove(beside(leftover))
            prepare(version)
        except BaseException:
            shutil.rmtree(beside("new"), ignore_errors=True)
            raise
        request["cloud"] = bool(read(STATUS_FILE).get("cloud_ok_at"))
        phase("check")

    if request["phase"] == "check":
        try:
            replace_with(beside("new"), aside=beside("old"))
            start()
            check(version, request["cloud"])
        except Exception as e:
            print(f"Check failed: {e!r}", flush=True)
            request["error"] = str(e) if isinstance(e, UpdateError) else type(e).__name__
            phase("go back")
        else:
            phase("keep")

    if request["phase"] == "go back":
        # If this fails nothing is deleted, and systemd runs it again
        replace_with(beside("old"), aside=beside("broken"))
        start()
        for leftover in ("new", "broken"):
            shutil.rmtree(beside(leftover), ignore_errors=True)
        raise UpdateError(request["error"])

    shutil.rmtree(beside("old"), ignore_errors=True)


def main():
    request = read(REQUEST_FILE)
    if not request:
        REQUEST_FILE.unlink(missing_ok=True)  # unreadable: the cloud asks again
        return
    result = {"id": request["id"], "error": None}
    if read(RESULT_FILE).get("id") != request["id"]:
        print(f"Updating to {request['version']}, phase: {request.get('phase', 'prepare')}", flush=True)
        try:
            run(request)
            print("Updated", flush=True)
        except Exception as e:
            print(f"Update failed: {e!r}", flush=True)
            if not isinstance(e, UpdateError) and request.get("phase", "prepare") != "prepare":
                sys.exit(1)  # half done: systemd tries again
            result["error"] = str(e) if isinstance(e, UpdateError) else type(e).__name__
        write(RESULT_FILE, result)
    REQUEST_FILE.unlink()


if __name__ == "__main__":
    main()
