# screenwarden

Linux parental screen time control daemon.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/voparin/screenwarden/main/scripts/get-screenwarden.sh | sudo bash
```

This installs into `/opt/screenwarden`, asks for the child's username and a
dashboard password, and starts the service. Run it again to update. To remove
screenwarden with its settings and usage data, add `-s -- --uninstall` after `bash`.

## Usage

The parent dashboard is available at `http://<child-machine-ip>:8080`.
