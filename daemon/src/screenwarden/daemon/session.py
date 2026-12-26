import subprocess


class SessionDetector:
    def __init__(self, username: str):
        self._username = username

    def _list_sessions(self) -> str:
        result = subprocess.run(
            ["loginctl", "list-sessions", "--no-pager"],
            capture_output=True,
            text=True,
        )
        return result.stdout

    def _session_properties(self, session_id: str) -> dict[str, str]:
        command = ["loginctl", "show-session", session_id]
        for name in ("Active", "State", "Class", "LockedHint", "Type", "Desktop", "TTY"):
            command += ["-p", name]
        result = subprocess.run(command, capture_output=True, text=True)
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def get_unlocked_sessions(self) -> dict[str, dict[str, str]]:
        """Sessions, with their properties, that nothing says are locked."""
        unlocked = {}
        for session_id in self.get_session_ids():
            props = self._session_properties(session_id)
            if (
                props.get("State") != "closing"
                and props.get("Class", "user") == "user"
                and props.get("LockedHint", "no") == "no"
            ):
                unlocked[session_id] = props
        return unlocked

    @staticmethod
    def at_the_screen(sessions: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
        return {i: props for i, props in sessions.items() if props.get("Active", "yes") == "yes"}

    def is_active(self) -> bool:
        """Whether the user is at the screen now, not just logged in.

        A session left behind with "switch user", or a locked one, takes none
        of the child's time. If loginctl tells nothing, it counts as in use.
        """
        return bool(self.at_the_screen(self.get_unlocked_sessions()))

    def get_session_ids(self) -> list[str]:
        # A user can have several sessions (desktop, SSH, and on newer systemd
        # a "manager" one), in no useful order, so callers get all of them.
        session_ids = []
        output = self._list_sessions()
        for line in output.splitlines():
            parts = line.split()
            # loginctl columns: SESSION UID USER SEAT TTY
            if len(parts) >= 3 and parts[2] == self._username:
                session_ids.append(parts[0])
        return session_ids
