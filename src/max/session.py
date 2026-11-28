import json
import os
from pathlib import Path


class MaxSession:
    """Manages MAX session persistence (login_token)."""

    def __init__(self, session_name: str, sessions_dir: str = "sessions"):
        self.path = Path(sessions_dir) / f"{session_name}.max_session"

    def exists(self) -> bool:
        return self.path.exists()

    def delete(self) -> None:
        """Remove the persisted session file (e.g. after a server-side logout)."""
        self.path.unlink(missing_ok=True)

    def _read(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def load(self) -> str:
        """Returns login_token."""
        return self._read()["login_token"]

    def load_user_id(self) -> int | None:
        """Returns stored user_id, or None if not available."""
        return self._read().get("user_id")

    def load_device_id(self) -> str | None:
        """Returns stored device_id, or None if not available."""
        return self._read().get("device_id")

    def save(self, login_token: str, user_id: int | None = None,
             device_id: str | None = None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict = {"login_token": login_token}
        if user_id is not None:
            payload["user_id"] = user_id
        if device_id is not None:
            payload["device_id"] = device_id
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(self.path, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


def extract_max_user_id(data: dict, max_session: MaxSession) -> int | None:
    """Search for user_id across multiple known locations of a MAX API response.

    MAX returns user_id in different places depending on the opcode and
    server version: top-level, inside ``profile``, ``account``, ``me``,
    or ``tokenAttrs.LOGIN``.
    """
    candidates: list[dict] = [data]
    for sub_key in ("account", "profile", "user", "me"):
        sub = data.get(sub_key)
        if isinstance(sub, dict):
            candidates.append(sub)
    login_attrs = ((data.get("tokenAttrs") or {}).get("LOGIN")) or {}
    if isinstance(login_attrs, dict):
        candidates.append(login_attrs)

    for obj in candidates:
        for key in ("userId", "sn", "id"):
            val = obj.get(key)
            if val is not None:
                try:
                    uid = int(val)
                    if uid > 0:
                        return uid
                except (ValueError, TypeError):
                    pass

    # Fall back to previously stored user_id in session (if it exists)
    try:
        stored = max_session.load_user_id()
        if stored:
            return stored
    except FileNotFoundError:
        pass
    return None
