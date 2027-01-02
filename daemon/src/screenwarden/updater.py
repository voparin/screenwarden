"""Updates screenwarden when the parent asks for it on the parent page.

Runs apart from the daemon, from a copy outside the environment and with the
system's Python, because it replaces that environment and restarts the daemon. So:
standard library only, and nothing from this package. See daemon/update.py.

The new version is prepared in a copy, next to the running one, and then the two are
swapped. If the new one does not work, the old one comes back. The request file says
how far this got, so that it is finished after a power cut too: systemd starts this
again at boot for as long as that file exists.
"""
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

VENV = Path("/opt/screenwarden")
STATUS_FILE = Path("/run/screenwarden/status.json")
REQUEST_FILE = Path("/var/lib/screenwarden/update-request.json")
RESULT_FILE = Path("/var/lib/screenwarden/update-result.json")
# Held by this or by the installer, whichever is at work
LOCK_FILE = Path("/run/screenwarden/update.lock")
# The daemon writes its status twice a minute
START_TIMEOUT_SECONDS = 90
# How many times the server may answer us, 10 seconds apart, before the new version reached it
SERVER_ANSWERS = 30
# A version asked for longer ago may have been withdrawn
REQUEST_SECONDS = 3600
# How often the new version may crash and be started again by systemd
CRASHES = 3
# Certain to be refused. Every computer has another, because the server limits requests by token.
NO_TOKEN = f"none-{uuid.uuid4().hex}"


INSTALLED_IS_BROKEN = "the installed version does not work"


class UpdateError(Exception):
    """Its text is shown to the parent, translated in app.js."""


class Expired(Exception):
    """Nothing happened yet, and the cloud should say again what to install."""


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


def discard(path: Path):
    """An environment under its own name is always whole, so move it away before deleting it."""
    remove(beside("broken"))
    if path.exists():
        path.rename(beside("broken"))
        remove(beside("broken"))


def parse(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def installed() -> str:
    code = "from importlib.metadata import version; print(version('screenwarden'))"
    return subprocess.run([VENV / "bin/python", "-I", "-c", code], cwd="/", check=True, timeout=60,
                          capture_output=True, text=True).stdout.strip()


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
        subprocess.run([VENV / "bin/screenwarden", "install"], cwd="/", stdin=subprocess.DEVNULL, timeout=300,
                       check=True)
    except subprocess.TimeoutExpired as e:
        # The icons come last, and a slow desktop says nothing about the service: check() does
        print(f"screenwarden install: {e}", flush=True)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"screenwarden install: {e}", flush=True)
        raise UpdateError("the new version did not start")


def restart():
    """Only the service, for when a full disk keeps start() from writing its files."""
    try:
        subprocess.run(["systemctl", "restart", "screenwarden"], timeout=120, check=True)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"systemctl restart: {e}", flush=True)


def refuses(server: str, token: str = NO_TOKEN) -> bool:
    """True if syncing works there: the database had to be asked to refuse this token."""
    request = urllib.request.Request(
        f"{server.rstrip('/')}/sync", data=b'{"users": []}', method="POST",
        headers={"Content-Type": "application/json", "X-Device-Token": token})
    try:
        # Not more patient than the daemon, or a slow network would count against it
        urllib.request.urlopen(request, timeout=5).close()
    except urllib.error.HTTPError as e:
        return e.code == 401
    except Exception as e:  # also whatever a router answers in the server's place
        print(f"No answer from the server: {e!r}", flush=True)
    return False


def check(version: str, server: str | None, token: str | None = None):
    """Returns once one process of this version went through its loop twice, and reached the server if given.

    Without internet it waits: the limits work, and that is not the new version's fault.
    Without a server this is the way back, where running is enough: a full disk keeps the
    limits from working too, and only getting to the end frees it.
    """
    last = None
    looped = False
    answered = crashes = 0
    # Moves on with every sign of life
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline and crashes <= CRASHES:
        status = read(STATUS_FILE)
        if server and not status.get("limits_work", True):
            status = {}
        if status.get("version") == version and "pid" in status and "updated_at" in status:
            if last is None or last["pid"] != status["pid"]:
                crashes += last is not None
                last, looped = status, False
                deadline = time.monotonic() + START_TIMEOUT_SECONDS
            # Not "later": the clock may be set back meanwhile
            elif status["updated_at"] != last["updated_at"]:
                last, looped = status, True
                deadline = time.monotonic() + START_TIMEOUT_SECONDS
            if looped and (status.get("cloud_ok_at") or not server):
                return
        if looped:
            asked = time.monotonic()
            if refuses(server):
                answered += 1
                # Asked here, apart from the new version, which might send a wrong token
                if token and refuses(server, token):
                    print("The parent disconnected this computer", flush=True)
                    return
            # Nobody watched the new version meanwhile, which can be minutes on a bad network
            deadline += time.monotonic() - asked
            if answered > SERVER_ANSWERS:
                # Then the parent could not even send the next update
                raise UpdateError("the new version did not reach the server")
        time.sleep(10 if looped else 1)
    raise UpdateError("the new version did not start")


def run(request: dict):
    """Ends with the new version, or with the old one and an UpdateError."""
    version = request["version"]

    def phase(name: str, optional: bool = False):
        try:
            write(REQUEST_FILE, {**request, "phase": name})
        except OSError as e:
            if not optional:
                raise
            # A full disk, and going on is what frees it. Interrupted now, it checks once more.
            print(f"Could not write {REQUEST_FILE}: {e!r}", flush=True)
        request["phase"] = name

    if request.get("phase", "prepare") == "prepare":
        # Asked here and not when the parent pressed the button: the installer may have run since
        request["from"] = installed()
        if parse(request["from"]) >= parse(version):
            print(f"{request['from']} is installed already", flush=True)
            try:
                start()
                check(request["from"], request["server"], request.get("token"))
            except UpdateError as e:
                print(f"Check failed: {e!r}", flush=True)
                # There is nothing to go back to
                raise UpdateError(INSTALLED_IS_BROKEN)
            return
        try:
            for leftover in ("new", "old"):
                discard(beside(leftover))
            while not refuses(request["server"]):
                time.sleep(10)  # switched on again without internet, for example
            if abs(time.time() - request["asked_at"]) > REQUEST_SECONDS:
                raise Expired
            prepare(version)
            phase("check")
        except BaseException:
            shutil.rmtree(beside("new"), ignore_errors=True)
            raise

    if request["phase"] == "check":
        try:
            replace_with(beside("new"), aside=beside("old"))
            start()
            check(version, request["server"], request.get("token"))
        except Exception as e:
            print(f"Check failed: {e!r}", flush=True)
            request["error"] = str(e) if isinstance(e, UpdateError) else type(e).__name__
            phase("go back", optional=True)
        else:
            phase("keep", optional=True)

    if request["phase"] == "go back":
        # If this fails the old version stays, and systemd runs it again
        replace_with(beside("old"), aside=beside("broken"))
        # Before the restart: on a full disk this makes room for what the daemon has only in memory
        for leftover in ("new", "broken"):
            shutil.rmtree(beside(leftover), ignore_errors=True)
        try:
            start()
        except UpdateError:
            restart()
        try:
            check(request["from"], server=None)
        except UpdateError:
            raise RuntimeError("the old version is not running yet")
        raise UpdateError(request["error"])

    try:
        discard(beside("old"))
    except OSError as e:
        print(f"Could not clean up: {e!r}", flush=True)  # the next update does


def main():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    # Nobody else may even read it: that is enough to lock it
    with os.fdopen(os.open(LOCK_FILE, os.O_WRONLY | os.O_CREAT, 0o600), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        handle_request()


def handle_request():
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
        except Expired:
            print("This was asked for long ago, asking again", flush=True)
            REQUEST_FILE.unlink()
            return
        except Exception as e:
            print(f"Update failed: {e!r}", flush=True)
            if not isinstance(e, UpdateError) and request.get("phase", "prepare") != "prepare":
                sys.exit(1)  # half done: systemd tries again
            result["error"] = str(e) if isinstance(e, UpdateError) else type(e).__name__
        # Only this is tried again, not the whole update
        while True:
            try:
                write(RESULT_FILE, result)
                break
            except OSError as e:
                print(f"Could not write {RESULT_FILE}: {e!r}", flush=True)
                time.sleep(60)
    REQUEST_FILE.unlink()


if __name__ == "__main__":
    main()
