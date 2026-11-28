"""
Bridge-friendly wrapper around PyMax's SocketMaxClient.

Uses native TCP/SSL protocol (api.oneme.ru:443) with binary msgpack framing.
Tokens obtained via NativeMaxAuth work here (unlike vkmax WebSocket).
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from pydantic import model_serializer
from pymax import SocketMaxClient
from pymax.payloads import UserAgentPayload
from pymax.static.enum import Opcode

from .device_profile import user_agent_dict

# Apply runtime patch for pymax LZ4 buffer-size bug (see _pymax_patch.py).
from . import _pymax_patch as _  # noqa: F401

log = logging.getLogger("bridge.max.client")

# Dummy phone — required by PyMax constructor but unused for token auth.
_DUMMY_PHONE = "+70000000000"

class DeviceUserAgent(UserAgentPayload):
    """pymax's userAgent model, extended to carry exactly what
    ``device_profile.user_agent_dict()`` declares.

    The WEB profile adds ``pushDeviceType`` / ``isPwa`` and has no
    ``buildNumber`` / ``clientSessionId``; pymax's model hard-codes the latter
    two with defaults.  Fields left unset are omitted from the wire so the
    runtime handshake matches the auth-time one field for field.
    """

    push_device_type: str | None = None
    is_pwa: bool | None = None
    client_session_id: int | None = None  # type: ignore[assignment]
    build_number: int | None = None  # type: ignore[assignment]

    @model_serializer(mode="wrap")
    def _omit_unset(self, handler):
        return {k: v for k, v in handler(self).items() if v is not None}


def _rebind_login_user_agent() -> None:
    """Make pymax's LOGIN payload serialise our model, not its parent.

    ``SyncPayload`` declares ``user_agent: UserAgentPayload``, and pydantic v2
    serialises nested models by the *declared* type: the WEB-only fields would
    be dropped and ``buildNumber: null`` / ``clientSessionId: null`` emitted —
    a handshake/login mismatch MAX would reject.  The handshake itself is safe
    (pymax dumps the model top-level there).
    """
    from pymax.payloads import SyncPayload
    SyncPayload.__annotations__["user_agent"] = DeviceUserAgent
    SyncPayload.model_fields["user_agent"].annotation = DeviceUserAgent
    SyncPayload.model_rebuild(force=True)


_rebind_login_user_agent()

# pymax gates device types per transport: SocketMaxClient (TCP/SSL to
# api.oneme.ru) accepts only ANDROID/IOS/DESKTOP and reserves WEB for its
# websocket client.  The gate is pymax's own; the MAX server takes the WEB
# profile over TCP just fine (verified 2026-09-12 with NativeMaxAuth, which
# uses the same transport), and since that date WEB is the only profile MAX
# still issues phone-auth tokens for.
SocketMaxClient.allowed_device_types = {*SocketMaxClient.allowed_device_types, "WEB"}


def build_user_agent() -> UserAgentPayload:
    """Build the runtime handshake user agent.

    Always built here rather than left to pymax's defaults: pymax claims an
    outdated ``appVersion``, and MAX hands outdated clients video URLs the OK
    CDN refuses (see ``device_profile``).  The device type must also match the
    one used at authentication time, or MAX rejects the token with
    ``FAIL_WRONG_PASSWORD``.
    """
    ua = user_agent_dict()
    log.info("MAX handshake: device=%s appVersion=%s build=%s",
             ua["deviceType"], ua["appVersion"], ua.get("buildNumber", "-"))
    # Keys are the wire (camelCase) names — the model accepts aliases.
    return DeviceUserAgent(**ua)


@dataclass(frozen=True)
class ChatInfo:
    kind: str
    participants: frozenset[int] = frozenset()

    @classmethod
    def from_metadata(cls, kind, participants):
        if kind not in ("CHAT", "CHANNEL", "DIALOG"):
            return None
        ids = frozenset(int(value) for value in (participants or {}) if str(value).isdecimal())
        return cls(kind, ids)


class BridgeMaxClient:
    """Thin wrapper around PyMax SocketMaxClient for bridge use.

    Provides:
    - Token-based connect + login (no phone auth at runtime)
    - invoke_method(opcode, payload) for compatibility with media.py
    - Raw packet callback for listener.py
    - Clean disconnect
    """

    def __init__(self, token: str, device_id: str, sessions_dir: str = "sessions") -> None:
        self._token = token
        self._device_id = device_id
        self._inner: SocketMaxClient | None = None
        self._raw_callback: Any = None
        # Persistent per-device work_dir inside the sessions volume.
        # Pymax stores a small SQLite DB here (~20 KB, 1 row with
        # device_id + token).  Must survive container restarts — /tmp
        # can be wiped by the OS, corrupting the DB mid-write.
        self._work_dir = str(Path(sessions_dir) / "pymax" / device_id)

    async def connect_and_login(self) -> dict[str, Any]:
        """Connect via TCP/SSL, handshake, and login with stored token."""
        work_dir = Path(self._work_dir)
        work_dir.mkdir(parents=True, exist_ok=True)

        # If session.db exists but is corrupted, remove it so pymax
        # recreates a fresh one.  This handles the edge case where the
        # container was killed mid-write (e.g. OOM, docker stop -t 0).
        session_db = work_dir / "session.db"
        if session_db.exists():
            try:
                import sqlite3
                conn = sqlite3.connect(str(session_db))
                conn.execute("PRAGMA main.table_info('auth')")
                conn.close()
            except Exception:
                log.warning("Corrupted pymax session.db detected, recreating: %s", session_db)
                session_db.unlink(missing_ok=True)
                # Also remove WAL/SHM journal files
                for suffix in ("-wal", "-shm", "-journal"):
                    (work_dir / f"session.db{suffix}").unlink(missing_ok=True)

        self._inner = SocketMaxClient(
            phone=_DUMMY_PHONE,
            token=self._token,
            device_id=UUID(self._device_id),
            send_fake_telemetry=False,
            reconnect=False,
            work_dir=self._work_dir,
            headers=build_user_agent(),
        )
        # Silence PyMax's own logger to avoid duplicate output
        self._inner.logger.setLevel(logging.WARNING)

        # If we registered a raw callback before connect, attach it now
        if self._raw_callback is not None:
            self._inner.add_raw_receive_handler(self._raw_callback)

        # connect() does TCP/SSL + handshake (opcode 6)
        await self._inner.connect(self._inner.user_agent)

        # _sync() does login (opcode 19) with token
        await self._inner._sync(self._inner.user_agent)

        # Start ping and background tasks
        await self._inner._post_login_tasks(sync=False)

        # Give the MAX server a moment to transition the session to ONLINE state
        # before the first send.  Without this, the first operation after a
        # reconnect can fail with "Must be ONLINE session" [proto.state].
        await asyncio.sleep(1.0)

        log.info("Connected and logged in via native protocol (device_id=%s)", self._device_id)
        return {}

    def set_raw_callback(self, callback: Any) -> None:
        """Register a callback for all incoming raw packets.

        Must be called before connect_and_login().
        Signature: async def callback(data: dict) -> None
        """
        self._raw_callback = callback
        if self._inner is not None:
            self._inner.add_raw_receive_handler(callback)

    @property
    def inner(self) -> SocketMaxClient:
        if self._inner is None:
            raise RuntimeError("Not connected")
        return self._inner

    # ── Message operations (delegate to PyMax) ─────────────────

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_to: int | None = None,
        elements: list[dict] | None = None,
        cid: int | None = None,
    ) -> dict[str, Any]:
        """Send a text message, optionally as a reply.

        If *elements* are provided, or *reply_to* is set, the message is sent
        via the raw protocol path so we control the exact msgpack types.
        PyMax's ReplyLink serialises messageId as a *string*, but the MAX
        server requires an *integer* — using _send_message_raw avoids this.
        """
        if elements is not None or reply_to is not None or cid is not None:
            return await self._send_message_raw(chat_id, text, reply_to, elements or [], cid=cid, notify=elements is None and reply_to is None)

        msg = await self.inner.send_message(
            text=text,
            chat_id=chat_id,
            reply_to=reply_to,
        )
        # Convert PyMax Message to dict for compatibility
        if msg is None:
            return {}
        return {"payload": {"message": {"id": msg.id, "chatId": msg.chat_id}}}

    async def _send_message_raw(
        self,
        chat_id: int,
        text: str,
        reply_to: int | None,
        elements: list[dict],
        cid: int | None = None,
        notify: bool = False,
    ) -> dict[str, Any]:
        """Send message with explicit elements, bypassing PyMax markdown parsing."""
        link = None
        if reply_to:
            # MAX protocol requires messageId as integer, not string.
            link = {"type": "REPLY", "messageId": int(reply_to)}

        payload = {
            "chatId": chat_id,
            "message": {
                "text": text,
                "cid": cid or int(time.time() * 1000),
                "elements": elements,
                "attaches": [],
                **({"link": link} if link else {}),
            },
            "notify": notify,
        }

        data = await self.inner._send_and_wait(
            opcode=Opcode(64),  # MSG_SEND
            payload=payload,
        )
        return data

    async def edit_message(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        elements: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Edit an existing message.

        If *elements* are provided they are sent directly, bypassing PyMax's
        own markdown parser.
        """
        if elements is not None:
            return await self._edit_message_raw(chat_id, message_id, text, elements)

        msg = await self.inner.edit_message(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
        )
        if msg is None:
            return {}
        return {"payload": {"message": {"id": msg.id, "chatId": msg.chat_id}}}

    async def _edit_message_raw(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        elements: list[dict],
    ) -> dict[str, Any]:
        """Edit message with explicit elements, bypassing PyMax markdown parsing."""
        payload = {
            "chatId": chat_id,
            "messageId": message_id,
            "text": text,
            "elements": elements,
            "attaches": [],
        }

        data = await self.inner._send_and_wait(
            opcode=Opcode(67),  # MSG_EDIT
            payload=payload,
        )
        return data

    async def delete_message(
        self,
        chat_id: int,
        message_ids: list[int],
    ) -> bool:
        """Delete messages."""
        return await self.inner.delete_message(
            chat_id=chat_id,
            message_ids=message_ids,
            for_me=False,
        )

    @property
    def account_id(self) -> int | None:
        return getattr(self.inner.me, "id", None)

    def available_groups(self) -> list[dict]:
        groups = []
        for kind, collection in (("CHAT", self.inner.chats), ("CHANNEL", self.inner.channels)):
            for chat in collection:
                groups.append({
                    "id": chat.id, "title": chat.title or f"{kind.title()} {chat.id}",
                    "type": kind, "members": getattr(chat, "participants_count", None),
                })
        return sorted(groups, key=lambda group: group["title"].lower())

    async def group_title(self, chat_id: int) -> str | None:
        chats = await self.inner.get_chats([chat_id])
        for chat in chats:
            if chat.id == chat_id:
                return chat.title or str(chat_id)
        return None

    async def chat_info(self, chat_id: int) -> ChatInfo | None:
        for collection, kind in ((self.inner.chats, "CHAT"), (self.inner.channels, "CHANNEL"),
                                 (self.inner.dialogs, "DIALOG")):
            for chat in collection:
                if chat.id == chat_id:
                    actual = getattr(chat, "type", getattr(chat, "chat_type", kind))
                    if actual != kind:
                        return None
                    return ChatInfo.from_metadata(kind, getattr(chat, "participants", None))
        response = await self.invoke_method(int(Opcode.CHAT_INFO), {"chatIds": [chat_id]})
        payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(payload, dict) or not isinstance(payload.get("chats"), list):
            return None
        matches = [chat for chat in payload["chats"] if isinstance(chat, dict) and chat.get("id") == chat_id]
        if payload.get("error") or len(matches) != 1:
            return None
        chat = matches[0]
        return ChatInfo.from_metadata(chat.get("type"), chat.get("participants"))

    async def get_users(self, user_ids: list[int]) -> list[Any]:
        """Resolve user info by IDs."""
        return await self.inner.get_users(user_ids)

    async def add_reaction(self, chat_id: int, message_id: str, emoji: str) -> dict:
        """Add an emoji reaction to a MAX message."""
        # Bypass pymax.add_reaction which serializes messageId as string —
        # MAX server requires it as an integer (validation error otherwise).
        return await self.invoke_method(opcode=178, payload={  # MSG_REACTION
            "chatId": chat_id,
            "messageId": int(message_id),
            "reaction": {"id": emoji},
        })

    async def remove_reaction(self, chat_id: int, message_id: str) -> dict:
        """Remove our reaction from a MAX message."""
        return await self.invoke_method(opcode=179, payload={  # MSG_CANCEL_REACTION
            "chatId": chat_id,
            "messageId": int(message_id),
        })

    # ── Raw protocol access (for media.py compatibility) ───────

    async def invoke_method(self, opcode: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a raw opcode+payload and wait for response.

        Compatibility layer for media.py which uses raw opcodes.
        """
        data = await self.inner._send_and_wait(
            opcode=Opcode(opcode),
            payload=payload,
        )
        return data

    # ── Lifecycle ──────────────────────────────────────────────

    @property
    def is_connected(self) -> bool:
        if self._inner is None or not self._inner.is_connected:
            return False
        # PyMax doesn't update is_connected when the socket dies —
        # the recv_task silently finishes but nobody clears the flag.
        # Check recv_task: if it's done, the socket is dead.
        rt = self._inner._recv_task
        if rt is not None and rt.done():
            return False
        # Check underlying socket health — fileno() returns -1 when closed.
        sock = getattr(self._inner, '_socket', None)
        if sock is not None:
            try:
                if sock.fileno() == -1:
                    return False
            except Exception:
                return False
        return True

    async def ping(self, timeout: float = 5.0) -> bool:
        """Send a PING to the MAX server and wait for a response.

        Returns True if the server responded within *timeout* seconds,
        False otherwise.  This is the only reliable way to detect dead
        connections — ``is_connected`` can still return True when the
        socket is half-dead (recv blocked in executor, send fails).
        """
        if not self.is_connected:
            return False
        try:
            await asyncio.wait_for(
                self._inner._send_and_wait(
                    opcode=Opcode.PING,
                    payload={"interactive": True},
                    cmd=0,
                ),
                timeout=timeout,
            )
            return True
        except Exception:
            return False

    @property
    def recv_task(self) -> asyncio.Task | None:
        """Expose recv_task for reconnect monitoring."""
        if self._inner is None:
            return None
        return self._inner._recv_task

    async def logout(self) -> bool:
        """Invalidate the current login_token server-side (Opcode.LOGOUT).

        Sends LOGOUT on the *live* connection — call this BEFORE disconnect().
        Unlike disconnect() (which only closes the socket, leaving the token
        reusable via login_by_token), this makes the token permanently dead;
        the account must re-auth via SMS afterwards.

        Returns True if the server acknowledged the logout, False on error.
        Caller is responsible for the subsequent disconnect()/listener stop
        and for deleting the local session file.
        """
        if self._inner is None:
            return False
        try:
            await self._inner._send_and_wait(opcode=Opcode.LOGOUT, payload={})
            log.info("Sent LOGOUT — token invalidated server-side")
            return True
        except Exception:
            log.exception("LOGOUT opcode failed")
            return False

    async def disconnect(self) -> None:
        """Clean shutdown — cancel all pymax background tasks then close socket."""
        if self._inner is not None:
            # _cleanup_client() cancels recv_task, outgoing_task and all
            # background tasks (ping etc.) started by _post_login_tasks().
            # The base close() is a no-op, so we must call this explicitly.
            try:
                await self._inner._cleanup_client()
            except Exception:
                pass
            # Explicitly close the underlying socket so that any executor threads
            # still blocked in recv()/send() unblock immediately.  Without this,
            # the thread holds the FD open and the MAX server may reject the new
            # connection (same device_id) before the old socket has timed out.
            sock = getattr(self._inner, '_socket', None)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            try:
                await self._inner.close()
            except Exception:
                pass
            self._inner = None
            log.info("Disconnected")
