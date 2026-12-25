#!/usr/bin/env python3
"""End-to-end test of get-screenwarden.sh. For throwaway machines only (CI):
installs, updates and removes screenwarden system-wide.

Usage: test-installer.py <wheel>   (needs pexpect, sudo and systemd)
"""
import subprocess
import sys
import time
import urllib.error
import urllib.request
from base64 import b64encode
from pathlib import Path

import pexpect

WHEEL = str(Path(sys.argv[1]).resolve())
SCRIPT = Path(__file__).with_name("get-screenwarden.sh")
PIPED = f"cat {SCRIPT} | sudo SCREENWARDEN_PACKAGE={WHEEL} bash"
UNIT = "/etc/systemd/system/screenwarden.service"
CONFIG = "/etc/screenwarden/config.yaml"


def sh(command, check=True):
    print("+", command, flush=True)
    return subprocess.run(command, shell=True, check=check, text=True, stdout=subprocess.PIPE).stdout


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


def check_running():
    assert "ExecStart=/opt/screenwarden/bin/screenwarden-daemon" in sh(f"cat {UNIT}")
    assert dashboard_status("s3cret") == 200
    assert dashboard_status("wrong") == 401
    sh("systemctl is-active screenwarden")


def main():
    # Fresh install, answering the prompts on a terminal while stdin is the pipe
    child = pexpect.spawn("bash", ["-c", PIPED], timeout=90, encoding="utf-8", logfile=sys.stdout)
    # sudo discards input typed in the instant it switches the terminal to raw
    # mode, which happens on the first read, so answer at a human pace
    child.delaybeforesend = 1
    child.expect("Linux username: ")
    child.sendline("kid")
    try:
        child.expect("password: ", timeout=15)
    except pexpect.TIMEOUT:
        print(sh("ps -eo pid,ppid,pgid,tpgid,tty,stat,wchan:20,args | grep -v '\\]$' | tail -25"))
        raise
    child.sendline("s3cret")
    child.expect(pexpect.EOF)
    child.close()
    assert child.exitstatus == 0
    check_running()
    print(sh("screenwarden --version"))

    # Update keeps the config
    config = sh(f"sudo cat {CONFIG}")
    assert "kid" in config
    sh(PIPED)
    assert sh(f"sudo cat {CONFIG}") == config
    check_running()

    # Uninstall leaves nothing behind
    uninstall = f"cat {SCRIPT} | sudo bash -s -- --uninstall"
    leftovers = f"ls -d /opt/screenwarden /etc/screenwarden /var/lib/screenwarden {UNIT} /usr/local/bin/screenwarden* 2>/dev/null"
    sh(uninstall)
    assert sh(leftovers, check=False) == ""

    # Update from the old layout: installed into the system Python
    sh(f"sudo python3 -m pip install -q --break-system-packages --ignore-installed {WHEEL}")
    sh("sudo mkdir -p /etc/screenwarden")
    subprocess.run(["sudo", "tee", CONFIG], input=config, text=True, check=True, stdout=subprocess.DEVNULL)
    unit = "[Service]\nExecStart=/usr/local/bin/screenwarden-daemon\n[Install]\nWantedBy=multi-user.target\n"
    subprocess.run(["sudo", "tee", UNIT], input=unit, text=True, check=True, stdout=subprocess.DEVNULL)
    sh(PIPED)
    check_running()
    assert subprocess.run(["sudo", "python3", "-m", "pip", "show", "-q", "screenwarden"]).returncode != 0
    sh(uninstall)
    assert sh(leftovers, check=False) == ""
    print("installer OK")


main()
