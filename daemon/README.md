# screenwarden

Linux parental screen time control daemon.

## Install

On the parent page, <https://screenwarden-cloud.onrender.com>, choose "Eszköz hozzáadása"
and run the command it shows on the child's computer:

```bash
curl -fsSL https://screenwarden-cloud.onrender.com/install.sh | sudo bash -s -- SW-XXXXXX
```

This installs into `/opt/screenwarden`, picks the computer's only non-admin account (or asks
which one when there are several), connects it to the parent page and checks that it works.
Run it without a code to update. To remove screenwarden with its settings and usage data,
use `--uninstall` in place of the code.

## Usage

Limits and extra time are set on the parent page. To use screenwarden without it, install
without a code and run `sudo screenwarden dashboard on`: it asks for a password and opens a
local dashboard at `http://<child-machine-ip>:8080`.

## Tray icon

On Ubuntu the time left shows in the top bar from the next login: the child sees their own,
an admin sees every child's with a link to the parent page. It only shows; closing it does
not lift the limit. GNOME on other distros needs the AppIndicator extension for it.
