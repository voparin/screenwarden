# screenwarden

Parental screen time control for Linux and Android.

| Folder | What it is |
|---|---|
| [`daemon/`](daemon/) | Linux daemon, CLI and local dashboard, published to PyPI as `screenwarden` |
| [`android/`](android/) | App for the child's phone, Android 6 and up |
| [`cloud/`](cloud/) | Cloud backend (FastAPI + PostgreSQL), deployed to Render |
| [`docs/`](docs/) | Design specs and implementation plans |
| [`scripts/`](scripts/) | Install script and smoke test |

## Development

Each part has its own `pyproject.toml` and virtualenv:

```bash
cd daemon   # or: cd cloud
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
```

## Releases

- **daemon:** push a `v*` tag to publish to PyPI.
- **cloud:** pushes to `main` that touch `cloud/` trigger a Render deploy.
- **android:** push an `android-v*` tag to publish a signed APK as a GitHub release.
