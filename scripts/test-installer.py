#!/usr/bin/env python3
"""End-to-end test of get-screenwarden.sh. For throwaway machines only (CI):
installs, updates and removes screenwarden system-wide, and adds users.

Usage: test-installer.py <wheel> <folder with newer wheels>   (needs pexpect, sudo and systemd)

The folder has version 99.0.0, and 99.1.0 whose service does not start.
"""
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from base64 import b64encode
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pexpect

WHEEL = str(Path(sys.argv[1]).resolve())
NEWER = Path(sys.argv[2]).resolve()
SCRIPT = Path(__file__).with_name("get-screenwarden.sh")
UNIT = "/etc/systemd/system/screenwarden.service"
CONFIG = "/etc/screenwarden/config.yaml"
LEFTOVERS = (f"ls -d /opt/screenwarden* /etc/screenwarden /var/lib/screenwarden /run/screenwarden {UNIT} "
             "/etc/systemd/system/screenwarden-update* /etc/systemd/system/*/screenwarden-update* "
             "/etc/xdg/autostart/screenwarden* /usr/local/bin/screenwarden* 2>/dev/null")


class FakeCloud(BaseHTTPRequestHandler):
    synced = []
    update = None
    version = None
    failed = None
    apps = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, reply = 200, {"commands": [], "config": {}}
        if self.headers.get("X-Device-Token", "").startswith("none-"):
            status = 401
        elif self.path == "/devices/register":
            if body["pairing_code"] == "SW-GOOD11":
                reply = {"device_token": "tok"}
            else:
                status, reply = 410, {}
        else:
            if "client" in body:
                FakeCloud.version = body["client"]["version"]
            FakeCloud.failed = body.get("update_failed")
            if FakeCloud.update:
                reply["update"] = FakeCloud.update
            FakeCloud.apps = body["users"][0].get("apps", [])
            FakeCloud.synced.append((self.headers["X-Device-Token"], body["users"][0]["username"]))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    def log_message(self, *args):
        pass


def sh(command, check=True):
    print("+", command, flush=True)
    result = subprocess.run(command, shell=True, text=True, stdout=subprocess.PIPE)
    print(result.stdout, flush=True)
    assert not check or result.returncode == 0, f"exit {result.returncode}"
    return result.stdout


def piped(*args):
    env = f"SCREENWARDEN_PACKAGE={WHEEL} SCREENWARDEN_API_URL={API}"
    return f"cat {SCRIPT} | sudo {env} bash -s -- {' '.join(args)}"


def dashboard_status(password):
    token = b64encode(f"parent:{password}".encode()).decode()
    request = urllib.request.Request("http://localhost:8080/", headers={"Authorization": f"Basic {token}"})
    for _ in range(20):
        try:
            return urllib.request.urlopen(request, timeout=5).status
        except urllib.error.HTTPError as e:
            return e.code
        except OSError:
            time.sleep(1)
    raise SystemExit("dashboard did not start:\n" + sh("sudo journalctl -u screenwarden --no-pager", check=False))


def wait_for(what, condition, seconds=240):
    print("waiting for", what, flush=True)
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise SystemExit(f"never happened: {what}\n" + sh(
                "sudo journalctl -u screenwarden -u screenwarden-update --no-pager | tail -100", check=False))
        time.sleep(1)


def update_from_the_parent_page():
    sh(f"printf '[global]\nno-index = true\nfind-links = {NEWER}\n' | sudo tee /etc/pip.conf")
    finished = lambda: subprocess.run("systemctl is-active -q screenwarden-update", shell=True).returncode != 0
    config = sh(f"sudo cat {CONFIG}")
    # The child must not be able to hold up updates
    assert sh("sudo stat -c '%U %a' /run/screenwarden/update.lock").strip() == "root 600"

    FakeCloud.update = {"id": "u1", "version": "99.0.0"}
    wait_for("the new version to report", lambda: FakeCloud.version == "99.0.0")
    wait_for("the end of the update", finished)
    assert sh("screenwarden --version").strip() == "99.0.0"

    # A copy that a finished update could not delete is not brought back
    sh("sudo cp -a /opt/screenwarden /opt/screenwarden.old && sudo touch /opt/screenwarden.old/stale")
    assert subprocess.run(piped().replace(WHEEL, "screenwarden==98.0.0"), shell=True).returncode != 0
    assert sh("ls -d /opt/screenwarden*").split() == ["/opt/screenwarden"]
    assert sh("ls /opt/screenwarden/stale 2>/dev/null", check=False) == ""

    # The broken one is replaced by the one before it
    FakeCloud.update = {"id": "u2", "version": "99.1.0"}
    installed = lambda: sh("/opt/screenwarden/bin/python -I -c 'from importlib.metadata import version as v; "
                           "print(v(\"screenwarden\"))'", check=False).strip()
    wait_for("the broken version", lambda: installed() == "99.1.0")
    # As if the computer was switched off now and on again later
    sh("sudo systemctl stop screenwarden-update")
    assert sh("systemctl is-enabled screenwarden-update").strip() == "enabled"
    assert sh("ls -d /opt/screenwarden*").split() == ["/opt/screenwarden", "/opt/screenwarden.old"]
    # The installer meanwhile goes back to the version that worked, even if it cannot install
    hopeless = piped().replace(WHEEL, "screenwarden==98.0.0")
    assert subprocess.run(hopeless, shell=True).returncode != 0
    assert installed() == "99.0.0"
    wait_for("the broken version again", lambda: installed() == "99.1.0")
    sh("sudo systemctl stop screenwarden-update")
    sh("sudo systemctl start --no-block screenwarden-update")
    wait_for("the report of the failure", lambda: FakeCloud.failed and FakeCloud.failed["id"] == "u2", seconds=420)
    assert FakeCloud.failed["error"] == "the new version did not start"
    FakeCloud.update = None
    wait_for("the end of the update", finished)
    assert FakeCloud.version == "99.0.0"
    assert sh("screenwarden --version").strip() == "99.0.0"
    sh("systemctl is-active screenwarden")
    assert sh("ls -d /opt/screenwarden*").split() == ["/opt/screenwarden"]
    assert sh(f"sudo cat {CONFIG}") == config
    sh("sudo rm /etc/pip.conf")


def apps_of_the_child():
    """A session and an app in it, started the way the desktop does."""
    sh("printf '[Desktop Entry]\nName=Paint\nName[hu]=Rajzoló\n' | sudo tee /usr/share/applications/org.example.Paint.desktop")
    sh("sudo systemd-run -q --unit=kid-session -p User=kid -p PAMName=login -E XDG_SESSION_CLASS=user sleep infinity")
    uid = sh("id -u kid").strip()
    wait_for("the child's session", lambda: subprocess.run(
        f"sudo test -S /run/user/{uid}/systemd/private", shell=True).returncode == 0, seconds=30)
    sh("loginctl list-sessions --no-pager")
    # From within the child's session, as only that may move a program into a scope there
    sh("sudo systemd-run --user -M kid@.host -q --unit=desktop systemd-run --user --scope -q --slice=app.slice "
       "--unit=app-gnome-org.example.Paint-123.scope sleep infinity")
    time.sleep(2)
    sh(f"systemd-cgls --no-pager /user.slice/user-{uid}.slice", check=False)
    wait_for("the app on the parent page", lambda: [a["name"] for a in FakeCloud.apps] == ["Rajzoló"], seconds=90)
    assert "Rajzoló" in json.loads(sh("sudo -u kid cat /run/screenwarden/users/kid.json"))["apps"][0]["name"]
    sh("sudo systemctl stop kid-session; sudo loginctl terminate-user kid", check=False)
    sh("sudo rm /usr/share/applications/org.example.Paint.desktop")


def uninstall():
    sh(f"cat {SCRIPT} | sudo bash -s -- --uninstall")
    assert sh(LEFTOVERS, check=False) == ""


def main():
    sh("sudo useradd -m -s /bin/bash kid")
    sh("sudo useradd -m -s /bin/bash -G sudo mum")
    # Makes the runner look like a desktop computer
    sh("sudo apt-get update -qq && sudo apt-get install -y -qq xvfb dbus-x11 >/dev/null")
    sh("sudo mkdir -p /usr/share/xsessions /etc/xdg/autostart && sudo touch /usr/share/xsessions/test.desktop")
    candidates = "sudo /opt/screenwarden/bin/screenwarden children"

    # One command, no questions
    out = sh(piped("SW-GOOD11"))
    assert sh(candidates).split() == ["kid"]
    assert "Watching kid, limit 120" in out and "Connected to the parent page" in out and "Done." in out
    assert ("tok", "kid") in FakeCloud.synced
    assert "ExecStart=/opt/screenwarden/bin/screenwarden-daemon" in sh(f"cat {UNIT}")
    assert sh("ss -Hltn 'sport = :8080'") == "", "the dashboard should be off"

    # The tray icon: the child sees their own time, an admin the child's, others nothing
    entry = sh("cat /etc/xdg/autostart/screenwarden-tray.desktop")
    tray = entry.split("Exec=")[1].splitlines()[0]
    sh("sudo useradd -m -s /bin/bash guest")
    seen = {user: sh(f"sudo -H -u {user} xvfb-run -a dbus-run-session -- {tray} --check")
            for user in ("kid", "guest", "mum")}
    sh("sudo userdel -r guest", check=False)
    assert "Mára maradt: 2 óra 0 perc" in seen["kid"] and "parent_page=None" in seen["kid"]
    assert seen["guest"].strip().splitlines()[-1] == "None"
    assert "'kid'" in seen["mum"] and API in seen["mum"]

    # The child cannot forge what the icons show, nor see the admin's copy
    files = "/run/screenwarden/users/kid.json /run/screenwarden/users/admin/kid.json"
    assert sh(f"sudo stat -c '%U:%G %a' {files}").split("\n")[:2] == ["root:kid 640", "root:sudo 640"]
    assert subprocess.run(f"sudo -u kid cat {files.split()[1]}", shell=True, stderr=subprocess.DEVNULL).returncode != 0

    apps_of_the_child()

    # Update keeps the settings
    config = sh(f"sudo cat {CONFIG}")
    assert "Done." in sh(piped())
    assert sh(f"sudo cat {CONFIG}") == config
    update_from_the_parent_page()
    uninstall()

    # An expired code fails loudly, but the limit works; not a code at all changes nothing
    assert subprocess.run(piped("SW-OLD111"), shell=True).returncode != 0
    sh("systemctl is-active screenwarden")
    uninstall()
    assert subprocess.run(piped("hello"), shell=True).returncode != 0
    assert sh(LEFTOVERS, check=False) == ""

    # Two possible children: choose from a list on the terminal, while stdin is the pipe
    sh("sudo useradd -m -s /bin/bash bea")
    child = pexpect.spawn("bash", ["-c", piped("SW-GOOD11")], timeout=90, encoding="utf-8", logfile=sys.stdout)
    child.delaybeforesend = 1  # sudo drops input typed while it switches the terminal
    child.expect(r"1\) bea")
    child.expect(r"2\) kid")
    child.expect("Number")
    child.sendline("7")
    child.expect("Number")
    child.sendline("2")
    child.expect("Watching kid")
    child.expect("Done.")
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 0
    uninstall()

    # Update from the old layout: installed into the system Python, with a dashboard password
    sh(f"sudo python3 -m pip install -q --break-system-packages --ignore-installed {WHEEL}")
    sh("sudo mkdir -p /etc/screenwarden")
    old = (f"dashboard:\n  port: 8080\n  password_hash: {sha256(b's3cret').hexdigest()}\n"
           "users:\n  kid:\n    daily_limit_minutes: 45\n    warning_minutes: 5\n    grace_minutes: 5\n")
    subprocess.run(["sudo", "tee", CONFIG], input=old, text=True, check=True, stdout=subprocess.DEVNULL)
    unit = "[Service]\nExecStart=/usr/local/bin/screenwarden-daemon\n[Install]\nWantedBy=multi-user.target\n"
    subprocess.run(["sudo", "tee", UNIT], input=unit, text=True, check=True, stdout=subprocess.DEVNULL)
    assert "Watching kid, limit 45" in sh(piped())
    assert dashboard_status("s3cret") == 200
    assert dashboard_status("wrong") == 401
    assert subprocess.run(["sudo", "python3", "-m", "pip", "show", "-q", "screenwarden"]).returncode != 0
    uninstall()
    print("installer OK")


server = HTTPServer(("127.0.0.1", 0), FakeCloud)
API = f"http://127.0.0.1:{server.server_port}"
threading.Thread(target=server.serve_forever, daemon=True).start()
main()
