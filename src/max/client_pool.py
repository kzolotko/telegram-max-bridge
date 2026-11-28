from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from urllib.parse import quote
from contextlib import contextmanager

from pymax.exceptions import Error as MaxError
from pymax.files import File as PyMaxFile

from .bridge_client import BridgeMaxClient
from ..delivery import DeliveryFailed, DeliveryJournal, UnconfirmedDelivery
from ..types import AppConfig, MediaInfo, UserMapping
from .session import MaxSession
from .media import (
    get_upload_url, upload_photo_to_url, send_photo_message,
    get_file_upload_url, upload_file_to_url,
    send_file_message,
    send_multi_media_message,
)

if TYPE_CHECKING:
    from .listener import MaxListener


log = logging.getLogger("bridge.max.pool")


def wire_filename(name: str) -> str:
    """Encode a file name the way web.max.ru does for FILE_UPLOAD.

    pymax puts ``file.file_name`` verbatim into the upload's
    ``Content-Disposition: attachment; filename=...`` header.  Raw UTF-8 there
    reaches the MAX upload server as latin-1 mojibake — "расписание уроков"
    arrived garbled on 2026-09-12.  The web client sends
    ``filename=${encodeURIComponent(name)}`` (percent-encoded, unquoted), and
    the server decodes that; ``quote`` with this safe set is the exact
    JavaScript ``encodeURIComponent`` escape set.
    """
    return quote(name, safe="-_.!~*'()")

# Connection checks before submitting a write.
_CONNECTION_RETRIES = 2

# Seconds to wait for the listener's reconnect loop to recover
# before retrying a failed send.  The listener detects dead connections
# instantly (via ``await recv_task``) and reconnects with ~3-4 s total
# (2 s delay + 1-2 s connect + 1 s post-login).
_LISTENER_RECONNECT_WAIT = 4

@contextmanager
def preparing_attachments():
    # Only uploads happen here. No message has been submitted.
    try:
        yield
    except Exception as exc:
        raise DeliveryFailed("Could not prepare MAX attachment") from exc


class MaxClientPool:
    """Send-side interface to MAX, borrowing connections from MaxListener.

    The pool does NOT own connections.  Each user's MaxListener creates and
    maintains a single BridgeMaxClient (with its own reconnect loop).  The
    pool borrows that client for every send/edit/delete operation.

    This avoids the "session-kick cascade" that occurred when pool and
    listener each opened a separate connection with the same token — MAX
    server would kick the older session after ~4 minutes.
    """

    def __init__(self, config: AppConfig, journal: DeliveryJournal | None = None):
        self.journal = journal
        self.config = config
        self._listeners: dict[int, MaxListener] = {}  # max_user_id -> listener
        self._user_ids: list[int] = []

    async def init(self, users: list[UserMapping]) -> list[UserMapping]:
        """Validate MAX credentials for all users.

        Returns users whose session files exist and are loadable.
        Actual connections are created later by MaxListener.start().
        """
        valid = []
        for user in users:
            session = MaxSession(user.max_session, self.config.sessions_dir)
            if not session.exists():
                log.warning(
                    "MAX session not found for %s (%s) — skipping user",
                    user.name, user.max_session,
                )
                continue

            session.load()
            device_id = session.load_device_id()
            if not device_id:
                log.warning(
                    "No device_id in MAX session for %s — skipping user",
                    user.name,
                )
                continue

            self._user_ids.append(user.max_user_id)
            valid.append(user)
            log.info("Validated MAX credentials for %s (MAX ID: %d)", user.name, user.max_user_id)

        return valid

    def set_listener(self, max_user_id: int, listener: MaxListener) -> None:
        """Register a MaxListener whose client the pool will borrow for sends."""
        self._listeners[max_user_id] = listener

    def get_client(self, max_user_id: int) -> BridgeMaxClient | None:
        listener = self._listeners.get(max_user_id)
        return listener.client if listener else None

    def get_any_client(self) -> BridgeMaxClient | None:
        for listener in self._listeners.values():
            if listener.client:
                return listener.client
        return None

    def get_all_user_ids(self) -> list[int]:
        return list(self._user_ids)

    # ── Client access ─────────────────────────────────────────────────────────

    async def _get_live_client(self, max_user_id: int) -> BridgeMaxClient | None:
        """Get the listener's client if it's connected, else None.

        The pool does NOT reconnect — the listener's own _reconnect_loop
        handles that.  The retry loop in each send method waits for the
        listener to recover.
        """
        listener = self._listeners.get(max_user_id)
        if not listener or not listener.client:
            return None
        if not listener.client.is_connected:
            return None
        return listener.client

    async def _ready_client(self, user_id: int | None) -> BridgeMaxClient:
        if user_id not in self._listeners:
            raise DeliveryFailed("No configured MAX account")
        for attempt in range(_CONNECTION_RETRIES + 1):
            client = await self._get_live_client(user_id)
            if client is not None:
                return client
            if attempt < _CONNECTION_RETRIES:
                await asyncio.sleep(_LISTENER_RECONNECT_WAIT)
        raise DeliveryFailed("No connected MAX client")

    def _reserve_cid(self, chat_id, sender_id):
        return self.journal.reserve_max_cid(chat_id, sender_id) if self.journal else None

    @staticmethod
    async def _submit(request):
        # Waiting for a connection is safe. Once submitted, a timeout may
        # mean the acknowledgement was lost after the message was accepted.
        try:
            response = await request
        except MaxError as exc:
            if exc.error == "no_message":
                raise UnconfirmedDelivery("MAX response has no message") from exc
            raise DeliveryFailed("MAX rejected the request") from exc
        except Exception as exc:
            raise UnconfirmedDelivery("MAX response unavailable") from exc
        payload = response.get("payload") if isinstance(response, dict) else None
        if isinstance(payload, dict) and payload.get("error"):
            raise DeliveryFailed("MAX rejected the request")
        return response

    @classmethod
    async def _confirmed_id(cls, request, chat_id: int) -> str:
        response = await cls._submit(request)
        payload = response.get("payload") if isinstance(response, dict) else None
        if not isinstance(payload, dict):
            raise UnconfirmedDelivery("Missing MAX acknowledgement")
        message = payload.get("message", payload if "type" in payload and "time" in payload else {})
        if not isinstance(message, dict):
            raise UnconfirmedDelivery("Invalid MAX message in acknowledgement")
        ids = {str(value) for value in (payload.get("messageId"), message.get("id"))
               if value is not None}
        if (len(ids) != 1 or message.get("chatId") not in (None, chat_id)
                or payload.get("chatId") not in (None, chat_id)):
            raise UnconfirmedDelivery("Ambiguous MAX acknowledgement")
        mid = ids.pop()
        if not mid.isascii() or not mid.isdecimal() or int(mid) <= 0:
            raise UnconfirmedDelivery("Invalid MAX message ID")
        return mid

    async def send_text(self, max_user_id: int, chat_id: int, text: str,
                        reply_to: str | None = None, elements: list[dict] | None = None) -> str:
        client = await self._ready_client(max_user_id)
        return await self._confirmed_id(client.send_message(
            chat_id=chat_id, text=text, reply_to=int(reply_to) if reply_to else None,
            elements=elements, cid=self._reserve_cid(chat_id, max_user_id),
        ), chat_id)

    async def edit_text(self, max_user_id: int, chat_id: int, message_id: str,
                        text: str, elements: list[dict] | None = None) -> None:
        client = await self._ready_client(max_user_id)
        confirmed = await self._confirmed_id(client.edit_message(
            chat_id=chat_id, message_id=int(message_id), text=text, elements=elements,
        ), chat_id)
        if confirmed != str(message_id):
            raise UnconfirmedDelivery("MAX acknowledged a different edit")

    async def delete_msg(self, max_user_id: int, chat_id: int, message_id: str) -> None:
        client = await self._ready_client(max_user_id)
        if await self._submit(client.delete_message(chat_id, [int(message_id)])) is not True:
            raise UnconfirmedDelivery("MAX did not confirm deletion")

    async def send_photo(self, max_user_id: int, chat_id: int, photo_data: bytes,
                         filename: str = "photo.jpg", caption: str = "", reply_to: str | None = None) -> str:
        client = await self._ready_client(max_user_id)
        with preparing_attachments():
            url = await get_upload_url(client)
            token = await upload_photo_to_url(url, photo_data, filename)
        return await self._confirmed_id(
            send_photo_message(client, chat_id, token, caption, reply_to, cid=self._reserve_cid(chat_id, max_user_id)), chat_id,
        )

    async def _upload_file_with_fallback(
        self, client: BridgeMaxClient, file_data: bytes,
        filename: str, content_type: str,
    ) -> dict:
        """Upload a file to MAX, trying pymax opcode 87 first, then HTTP multipart.

        Returns an attaches-ready dict like ``{"_type": "FILE", "fileId": ...}``.
        Raises RuntimeError if both methods fail.

        NOTE: Do NOT use asyncio.wait_for to cap pymax's timeout — cancelling
        ``_upload_file`` mid-flight corrupts pymax's connection state.
        """
        # ── Attempt 1: pymax FILE_UPLOAD (opcode 87) ──────────────────────
        try:
            pymax_file = PyMaxFile(raw=file_data, url=wire_filename(filename))
            attach = await client.inner._upload_file(pymax_file)
            if attach and attach.file_id:
                return {"_type": "FILE", "fileId": attach.file_id}
            log.warning("_upload_file returned no file_id for %r — trying HTTP fallback", filename)
        except Exception as e:
            log.warning("_upload_file failed for %r (%s) — trying HTTP fallback", filename, e)

        # ── Attempt 2: HTTP multipart via opcode 80 (FILE type) ───────────
        upload_url = await get_file_upload_url(client)
        file_info = await upload_file_to_url(upload_url, file_data, filename, content_type)
        if not file_info or not file_info.get("fileId"):
            raise RuntimeError(f"Both upload methods failed for {filename!r}")
        return file_info

    async def send_file(self, max_user_id: int, chat_id: int, file_data: bytes, filename: str,
                        content_type: str = "application/octet-stream", caption: str = "",
                        reply_to: str | None = None) -> str:
        client = await self._ready_client(max_user_id)
        with preparing_attachments():
            info = await self._upload_file_with_fallback(client, file_data, filename, content_type)
        return await self._confirmed_id(
            send_file_message(client, chat_id, info, caption, reply_to, cid=self._reserve_cid(chat_id, max_user_id)), chat_id,
        )

    async def react(self, max_user_id: int, chat_id: int, message_id: str, emoji: str | None) -> None:
        client = await self._ready_client(max_user_id)
        request = (client.add_reaction(chat_id, message_id, emoji) if emoji
                   else client.remove_reaction(chat_id, message_id))
        response = await self._submit(request)
        if not isinstance(response, dict) or not isinstance(response.get("payload"), dict):
            raise UnconfirmedDelivery("MAX did not confirm reaction")

    async def send_media_multi(self, max_user_id: int, chat_id: int, media_items: list[MediaInfo],
                               caption: str = "", reply_to: str | None = None,
                               elements: list[dict] | None = None) -> str:
        client = await self._ready_client(max_user_id)
        attaches = []
        with preparing_attachments():
            for item in media_items:
                if item.mime_type.startswith("image/"):
                    url = await get_upload_url(client)
                    token = await upload_photo_to_url(url, item.data, item.filename)
                    attaches.append({"_type": "PHOTO", "photoToken": token})
                else:
                    attaches.append(await self._upload_file_with_fallback(
                        client, item.data, item.filename, item.mime_type,
                    ))
        return await self._confirmed_id(
            send_multi_media_message(client, chat_id, attaches, caption, elements, reply_to,
                                     cid=self._reserve_cid(chat_id, max_user_id)),
            chat_id,
        )

    async def stop(self):
        # Pool doesn't own clients — listeners handle lifecycle.
        pass
