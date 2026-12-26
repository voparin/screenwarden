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
        result = subprocess.run(
            ["loginctl", "show-session", session_id,
             "-p", "Active", "-p", "State", "-p", "Class", "-p", "LockedHint"],
            capture_output=True,
            text=True,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def is_active(self) -> bool:
        """Whether the user is at the screen now, not just logged in.

        A session left behind with "switch user", or a locked one, takes none
        of the child's time. If loginctl tells nothing, it counts as in use.
        """
        return bool(self.get_sessions_in_use())

    def get_sessions_in_use(self) -> list[str]:
        in_use = []
        for session_id in self.get_session_ids():
            props = self._session_properties(session_id)
            if (
                props.get("Active", "yes") == "yes"
                and props.get("State") != "closing"
                and props.get("Class", "user") == "user"
                and props.get("LockedHint", "no") == "no"
            ):
                in_use.append(session_id)
        return in_use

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
