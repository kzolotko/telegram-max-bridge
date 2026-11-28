import fcntl
import hashlib
import logging
import os
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yaml

from .types import AdminBotConfig, AppConfig, BridgeEntry, BotBridgeConfig, UserMapping

_log = logging.getLogger("bridge.config")


# ── Telegram proxy ───────────────────────────────────────────────────────────
# Deployment-level setting, not part of the bridge topology: some hosts cannot
# reach Telegram's MTProto endpoints directly (e.g. RU datacenters), so they
# supply a SOCKS/HTTP proxy via the TELEGRAM_PROXY env var.  Applies to Pyrogram
# only — MAX traffic is never proxied and always goes direct.

TELEGRAM_PROXY_ENV = "TELEGRAM_PROXY"

# Schemes Pyrogram can map onto PySocks constants (socks.SOCKS4/SOCKS5/HTTP).
_PROXY_SCHEMES = ("socks4", "socks5", "http")

_proxy_cached: dict | None = None
_proxy_resolved = False


def load_telegram_proxy() -> dict | None:
    """Build a Pyrogram ``proxy`` dict from ``$TELEGRAM_PROXY``, or None if unset.

    Format: ``scheme://[user:pass@]host:port`` — e.g. ``socks5://127.0.0.1:1081``.
    Result is cached, so passing it at every ``Client(...)`` call site is cheap
    and logs only once.
    """
    global _proxy_cached, _proxy_resolved
    if _proxy_resolved:
        return _proxy_cached

    _proxy_resolved = True
    raw = (os.environ.get(TELEGRAM_PROXY_ENV) or "").strip()
    if not raw:
        _proxy_cached = None
        return None

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _PROXY_SCHEMES:
        raise ValueError(
            f"{TELEGRAM_PROXY_ENV} has unsupported scheme {parsed.scheme!r}. "
            f"Expected one of: {', '.join(_PROXY_SCHEMES)}"
        )
    if not parsed.hostname or not parsed.port:
        raise ValueError(
            f"{TELEGRAM_PROXY_ENV} must include host and port, e.g. "
            f"socks5://127.0.0.1:1081 (got {raw!r})"
        )

    proxy = {"scheme": scheme, "hostname": parsed.hostname, "port": parsed.port}
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password

    _log.info(
        "Telegram traffic via %s proxy %s:%d (MAX stays direct)",
        scheme, parsed.hostname, parsed.port,
    )
    _proxy_cached = proxy
    return proxy


def load_credentials(credentials_path: str | None = None) -> dict:
    """Load Telegram API credentials from credentials.yaml."""
    path = Path(credentials_path or "config/credentials.yaml")
    if not path.exists():
        raise FileNotFoundError(
            f"Credentials file not found: {path}\n"
            f"Run 'python -m src.setup credentials' to create it,\n"
            f"or copy credentials.example.yaml to credentials.yaml."
        )

    with open(path) as f:
        raw = yaml.safe_load(f) or {}

    if not raw.get("api_id"):
        raise ValueError("Missing api_id in credentials.yaml")
    if not raw.get("api_hash"):
        raise ValueError("Missing api_hash in credentials.yaml")

    creds = {"api_id": int(raw["api_id"]), "api_hash": str(raw["api_hash"])}

    # Optional bot tokens and admin settings
    # New name: max2tg_bridge_bot_token; fallback to old dm_bot_token
    bot_token = raw.get("max2tg_bridge_bot_token") or raw.get("dm_bot_token")
    if bot_token:
        creds["bot_bridge_token"] = str(bot_token)
    if raw.get("admin_bot_token"):
        creds["admin_bot_token"] = str(raw["admin_bot_token"])
    if raw.get("admin_ids"):
        creds["admin_ids"] = [int(uid) for uid in raw["admin_ids"]]

    return creds


def _parse_optional_sections(raw: dict, creds: dict) -> tuple['BotBridgeConfig | None', 'AdminBotConfig | None']:
    """Parse bot_bridge and admin_bot from credentials (primary) or config (fallback)."""
    # ── Bot bridge (DM + group forwarding) ──────────────────────────────────
    bot_bridge_cfg = None
    bot_token = creds.get("bot_bridge_token")
    if not bot_token:
        # Backward compat: read from config.yaml dm_bridge section
        dm_raw = raw.get("dm_bridge")
        if dm_raw:
            bot_token = dm_raw.get("bot_token")
    if bot_token:
        bot_bridge_cfg = BotBridgeConfig(bot_token=str(bot_token))

    # ── Admin bot ───────────────────────────────────────────────────────────
    admin_bot_cfg = None
    admin_bot_token = creds.get("admin_bot_token")
    admin_ids = creds.get("admin_ids")
    if not admin_bot_token:
        # Backward compat: read from config.yaml
        admin_raw = raw.get("admin_bot")
        if admin_raw:
            admin_bot_token = admin_raw.get("bot_token")
            if not admin_ids:
                admin_ids = [int(uid) for uid in admin_raw.get("admin_ids", [])]
    if admin_bot_token:
        if not admin_ids:
            raise ValueError("admin_ids must be set in credentials.yaml when admin_bot_token is provided")
        admin_bot_cfg = AdminBotConfig(bot_token=str(admin_bot_token), admin_ids=admin_ids)

    return bot_bridge_cfg, admin_bot_cfg


def _to_int(value, field_name: str, context: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"{context}.{field_name} must be an integer, got {value!r}"
        ) from None


def _parse_topology(raw: dict) -> tuple[list[UserMapping], list[BridgeEntry]]:
    """Parse new config format with top-level users and bridges sections."""
    for section in ("users", "bridges"):
        entries = raw.get(section, [])
        if not isinstance(entries, list) or any(not isinstance(row, dict) for row in entries):
            raise ValueError(f"{section} must be a list of mappings")
    # ── Parse users ─────────────────────────────────────────────────────────
    user_registry: dict[str, UserMapping] = {}
    for i, u in enumerate(raw.get("users", [])):
        for f in ("name", "telegram_user_id", "max_user_id"):
            if not u.get(f):
                raise ValueError(f"users[{i}].{f} is required")
        name = str(u["name"])
        if name in user_registry:
            raise ValueError(f"Duplicate user name: {name!r}")
        user_registry[name] = UserMapping(
            name=name,
            telegram_user_id=_to_int(u["telegram_user_id"], "telegram_user_id", f"users[{i}]"),
            max_user_id=_to_int(u["max_user_id"], "max_user_id", f"users[{i}]"),
        )

    # ── Parse bridges ───────────────────────────────────────────────────────
    bridges: list[BridgeEntry] = []
    seen_bridge_names: set[str] = set()
    for i, b in enumerate(raw.get("bridges", [])):
        for f in ("name", "telegram_chat_id", "max_chat_id", "users"):
            if not b.get(f):
                raise ValueError(f"bridges[{i}].{f} is required")

        name = str(b["name"])
        if name in seen_bridge_names:
            raise ValueError(f"Duplicate bridge name: {name!r}")
        seen_bridge_names.add(name)

        tg_chat_id = _to_int(b["telegram_chat_id"], "telegram_chat_id", f"bridges[{i}]")
        max_chat_id = _to_int(b["max_chat_id"], "max_chat_id", f"bridges[{i}]")

        user_names = b["users"]
        if not isinstance(user_names, list) or not user_names:
            raise ValueError(f"bridges[{i}].users must be a non-empty list")

        if not all(isinstance(item, str) for item in user_names):
            raise ValueError(f"bridges[{i}].users must contain user names")
        if len(set(user_names)) != len(user_names):
            raise ValueError(f"Duplicate user assignment in bridge {name!r}")
        for uname in user_names:
            uname = str(uname)
            if uname not in user_registry:
                raise ValueError(
                    f"bridges[{i}].users references unknown user {uname!r}. "
                    f"Available users: {', '.join(user_registry.keys())}"
                )
            bridges.append(BridgeEntry(
                name=name,
                telegram_chat_id=tg_chat_id,
                max_chat_id=max_chat_id,
                user=user_registry[uname],
            ))

    for field in ("telegram_user_id", "max_user_id"):
        ids = [getattr(user, field) for user in user_registry.values()]
        if len(ids) != len(set(ids)):
            raise ValueError(f"Multiple users have the same {field}")
    for field in ("telegram_chat_id", "max_chat_id"):
        routes = {}
        for entry in bridges:
            key = getattr(entry, field)
            if routes.setdefault(key, entry.name) != entry.name:
                raise ValueError(f"Multiple bridges use the same {field}")
    return list(user_registry.values()), bridges


def _load_new_format(raw: dict, creds: dict) -> AppConfig:
    users, bridges = _parse_topology(raw)
    if not bridges:
        raise ValueError("At least one bridge entry is required")

    bot_bridge_cfg, admin_bot_cfg = _parse_optional_sections(raw, creds)

    return AppConfig(
        api_id=creds["api_id"],
        api_hash=creds["api_hash"],
        users=users,
        bridges=bridges,
        bot_bridge=bot_bridge_cfg,
        admin_bot=admin_bot_cfg,
    )


def load_config(
    config_path: str | None = None,
    credentials_path: str | None = None,
) -> AppConfig:
    """Load bridge config + credentials from separate files.

    Supports two config formats:
      - New format: top-level ``users`` + ``bridges`` with user name references
      - Old format: inline ``user`` dict per bridge entry (backward compat)
    """
    path = Path(config_path or "config/config.yaml")
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    raw = read_topology(path)

    # Try loading credentials from the dedicated file first.
    # Fall back to config.yaml values for backwards compatibility.
    try:
        creds = load_credentials(credentials_path)
    except FileNotFoundError:
        if raw.get("api_id") and raw.get("api_hash"):
            creds = {"api_id": int(raw["api_id"]), "api_hash": str(raw["api_hash"])}
        else:
            raise FileNotFoundError(
                "credentials.yaml not found and config.yaml has no api_id/api_hash.\n"
                "Run 'python -m src.setup credentials' to set up Telegram API credentials."
            )

    return _load_new_format(raw, creds)


# ── Migration ────────────────────────────────────────────────────────────────

def migrate_config(config_path: str = "config/config.yaml") -> bool:
    """Convert old-format config.yaml to new format.

    Returns True if migration was performed, False if already new format.
    Backs up old file to config.yaml.bak before overwriting.
    """
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    document = read_topology(path)
    if not document.legacy:
        return False
    save_topology(path, document, backup_path=path.with_suffix(".yaml.bak"))
    return True


def _normalize_legacy(raw: dict) -> dict:
    users = {}
    groups = {}
    for i, bridge in enumerate(raw["bridges"]):
        if not isinstance(bridge, dict) or not isinstance(bridge.get("user"), dict):
            raise ValueError(f"bridges[{i}] requires an inline user")
        user = bridge["user"]
        name = user.get("name")
        if not name or not isinstance(name, str) or not bridge.get("name"):
            raise ValueError(f"bridges[{i}] requires bridge and user names")
        if users.setdefault(name, user) != user:
            raise ValueError(f"Conflicting legacy account definitions for {name!r}")
        route = {key: value for key, value in bridge.items() if key != "user"}
        group, members = groups.setdefault(bridge["name"], (route, []))
        if group != route:
            raise ValueError(f"Conflicting legacy chat pairs for {bridge['name']!r}")
        members.append(name)
    return {**raw, "users": list(users.values()),
            "bridges": [dict(group, users=members) for group, members in groups.values()]}


class TopologyDocument(dict):
    """An editable topology plus the revision from which it was read."""

    def __init__(self, data: dict, revision: bytes | None, legacy: bool = False):
        super().__init__(data)
        self.revision = revision
        self.legacy = legacy


def _contents(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _revision(content: bytes | None) -> bytes | None:
    return hashlib.sha256(content).digest() if content is not None else None


def read_topology(path: Path) -> TopologyDocument:
    content = _contents(path)
    raw = yaml.safe_load(content) if content else {}
    if not isinstance(raw, dict):
        raise ValueError("Expected a YAML mapping for the bridge topology")
    routes = raw.get("bridges")
    legacy = bool(isinstance(routes, list) and routes and not raw.get("users")
                  and any(isinstance(route, dict) and "user" in route for route in routes))
    if legacy:
        raw = _normalize_legacy(raw)
    _parse_topology(raw)
    return TopologyDocument(raw, _revision(content), legacy)


def save_topology(path: Path, data: TopologyDocument, *, backup_path: Path | None = None):
    # An empty bridge list is valid while the CLI is setting up the first user.
    _parse_topology(data)
    encoded = yaml.safe_dump(dict(data), allow_unicode=True, sort_keys=False).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if _revision(_contents(path)) != data.revision:
            raise ValueError("Configuration changed during editing. Reopen it and retry.")
        if backup_path is not None:
            shutil.copy2(path, backup_path)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temp_path = Path(temp.name)
            try:
                temp.write(encoded)
                temp.flush()
                os.fsync(temp.fileno())
                if path.exists():
                    shutil.copymode(path, temp_path)
                os.replace(temp_path, path)
            finally:
                temp_path.unlink(missing_ok=True)
        data.revision = _revision(encoded)
        data.legacy = False


class ConfigLookup:
    """Fast lookup tables for bridge routing.

    When multiple users are configured for the same chat, only the first
    user in config order (the *primary*) listens to that chat.  Other
    users' accounts are only used for sending when they are the original
    message author — this preserves authorship without duplicating
    messages.
    """

    def __init__(self, config: AppConfig):
        self.config = config

        # ── per-sender lookup (all entries) ──────────────────────────────────
        # (tg_chat_id, tg_user_id) -> BridgeEntry
        self._by_tg: dict[tuple[int, int], BridgeEntry] = {}
        # (max_chat_id, max_user_id) -> BridgeEntry
        self._by_max: dict[tuple[int, int], BridgeEntry] = {}

        # ── primary entry per chat (first in config wins) ───────────────────
        self._primary_by_tg: dict[int, BridgeEntry] = {}
        self._primary_by_max: dict[int, BridgeEntry] = {}

        # ── listening assignments (only primary gets each chat) ─────────────
        # tg_user_id -> [tg_chat_id, ...]
        self._tg_chats_for_user: dict[int, list[int]] = {}
        # max_user_id -> [max_chat_id, ...]
        self._max_chats_for_user: dict[int, list[int]] = {}

        for entry in config.bridges:
            u = entry.user
            self._by_tg[(entry.telegram_chat_id, u.telegram_user_id)] = entry
            self._by_max[(entry.max_chat_id, u.max_user_id)] = entry

            # Assign listening responsibility to the first user per chat
            if entry.telegram_chat_id not in self._primary_by_tg:
                self._primary_by_tg[entry.telegram_chat_id] = entry
                self._tg_chats_for_user.setdefault(u.telegram_user_id, []).append(
                    entry.telegram_chat_id
                )
            if entry.max_chat_id not in self._primary_by_max:
                self._primary_by_max[entry.max_chat_id] = entry
                self._max_chats_for_user.setdefault(u.max_user_id, []).append(
                    entry.max_chat_id
                )

    # ── sender-specific lookup ───────────────────────────────────────────────

    def get_bridge_by_tg(self, chat_id: int, tg_user_id: int) -> 'BridgeEntry | None':
        """Find bridge entry for a specific TG sender (authorship routing)."""
        return self._by_tg.get((chat_id, tg_user_id))

    def get_bridge_by_max(self, chat_id: int, max_user_id: int) -> 'BridgeEntry | None':
        """Find bridge entry for a specific MAX sender (authorship routing)."""
        return self._by_max.get((chat_id, max_user_id))

    # ── primary entry per chat ───────────────────────────────────────────────

    def get_primary_by_tg(self, chat_id: int) -> 'BridgeEntry | None':
        """Primary bridge entry for a TG chat (first configured user)."""
        return self._primary_by_tg.get(chat_id)

    def get_primary_by_max(self, chat_id: int) -> 'BridgeEntry | None':
        """Primary bridge entry for a MAX chat (first configured user)."""
        return self._primary_by_max.get(chat_id)

    # ── per-user chat lists (only chats where user is primary) ──────────────

    def get_tg_chat_ids_for_user(self, tg_user_id: int) -> list[int]:
        return self._tg_chats_for_user.get(tg_user_id, [])

    def get_max_chat_ids_for_user(self, max_user_id: int) -> list[int]:
        return self._max_chats_for_user.get(max_user_id, [])

    def get_unique_users(self) -> list[UserMapping]:
        """Deduplicated list of users."""
        if self.config.users:
            return list(self.config.users)
        # Fallback for old-format configs loaded without top-level users
        seen: dict[int, UserMapping] = {}
        for entry in self.config.bridges:
            seen.setdefault(entry.user.telegram_user_id, entry.user)
        return list(seen.values())
