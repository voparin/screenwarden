"""What the tray icon says. Kept apart from the drawing, so it can be tested."""
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

# The daemon writes every 30 seconds
STALE_SECONDS = 120


@dataclass
class View:
    icon: str
    label: str
    lines: list[str] = field(default_factory=list)
    parent_page: str | None = None
    version: str | None = None
    newer_version: str | None = None


def read_statuses(directory: Path, me: str) -> dict[str, dict]:
    """The people this user may see: an admin everyone, a child only themselves.

    The daemon's file permissions decide it. A child's file has no parent page.
    """
    statuses = {}
    try:
        files = sorted((directory / "admin").glob("*.json"))
    except OSError:
        files = []
    for path in [*files, directory / f"{me}.json"]:
        try:
            statuses[path.stem] = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
    return statuses


def duration(seconds: float) -> str:
    minutes = max(0, int(seconds + 59)) // 60
    if minutes < 60:
        return f"{minutes} perc"
    return f"{minutes // 60} óra {minutes % 60} perc"


def _short(seconds: float) -> str:
    minutes = max(0, int(seconds + 59)) // 60
    return f"{minutes // 60}:{minutes % 60:02d}"


def _state_line(status: dict) -> str:
    if status["state"] == "LOCKED":
        return "Lejárt a mai idő"
    if status["state"] == "GRACE":
        return f"Lejárt az idő, zárolás {duration(status['until_lock_seconds'])} múlva"
    return f"Mára maradt: {duration(status['remaining_seconds'])}"


def _icon(status: dict) -> str:
    return {"OK": "ok", "LOCKED": "locked"}.get(status["state"], "warning")


def build_view(statuses: dict[str, dict], me: str, now: float | None = None) -> View | None:
    """None when there is nothing for this user to see."""
    if not statuses:
        return None
    now = time.time() if now is None else now
    if all(now - s["updated_at"] > STALE_SECONDS for s in statuses.values()):
        return View("off", "", ["A ScreenWarden szolgáltatás nem fut"])

    if me in statuses:
        mine = statuses[me]
        apps = [f"    {app['name']}: {duration(app['seconds'])}" for app in mine.get("apps", [])]
        return View(
            _icon(mine),
            _short(mine["remaining_seconds"]),
            [_state_line(mine), f"Ma eddig: {duration(mine['used_seconds'])}",
             *(["Ma futott (a szülőd is látja):", *apps] if apps else [])],
            version=mine.get("version"),
        )

    lines = []
    for name, status in statuses.items():
        lines += [name, f"    {_state_line(status)}", f"    Ma eddig: {duration(status['used_seconds'])}"]
    first = next(iter(statuses.values()))
    return View(
        # One child: their state at a glance. More: only the shield, details in the menu.
        _icon(first) if len(statuses) == 1 else "ok",
        _short(first["remaining_seconds"]) if len(statuses) == 1 else "",
        lines,
        first.get("parent_page"),
        first.get("version"),
        first.get("newer_version"),
    )
