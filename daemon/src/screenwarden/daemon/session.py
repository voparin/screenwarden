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

    def is_active(self) -> bool:
        return bool(self.get_session_ids())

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
