"""
DM Bridge: forwards MAX direct messages to a Telegram bot and routes replies back.

Supports multiple users — each user's MAX DMs are forwarded to their
personal TG chat with the bot.

Handles all message types: text, photos, files, stickers, edits, deletes.
"""

import hashlib
import logging

from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.handlers import MessageHandler

from .telegram.sender import TelegramSender
from .delivery import AlreadySubmitted, DeliveryFailed, DeliveryJournal, DeliveryStatus, UnconfirmedDelivery
from .dm_store import DmStore, DmContext
from .max.client_pool import MaxClientPool
from .bridge.mirror_tracker import MirrorTracker
from .types import UserMapping, MediaInfo

log = logging.getLogger("bridge.dm")


class DmBridge:
    """Bridges MAX DMs ↔ TG bot personal chat for one or more users."""

    def __init__(
        self,
        bot_client: Client,
        max_pool: MaxClientPool,
        mirror_tracker: MirrorTracker,
        dm_store: DmStore,
        users: list[UserMapping],
        journal: DeliveryJournal,
    ):
        self.bot = bot_client
        self.max_pool = max_pool
        self.mirrors = mirror_tracker
        self.store = dm_store
        self.journal = journal
        self.users = users
        self._by_max: dict[int, UserMapping] = {u.max_user_id: u for u in users}
        self._by_tg: dict[int, UserMapping] = {u.telegram_user_id: u for u in users}
        self._allowed_tg_ids: set[int] = {u.telegram_user_id for u in users}

    async def start(self):
        """Register DM handlers on the (already-started) bot client."""
        user_filter = filters.user(list(self._allowed_tg_ids))
        self.bot.add_handler(
            MessageHandler(
                self._handle_bot_reply,
                filters.private & filters.reply & user_filter,
            )
        )
        self.bot.add_handler(
            MessageHandler(
                self._handle_bot_non_reply,
                filters.private & ~filters.reply & user_filter,
            )
        )
        me = await self.bot.get_me()
        user_names = ", ".join(u.name for u in self.users)
        log.info("DM bridge handlers registered: @%s (ID: %d) for users: %s",
                 me.username, me.id, user_names)

    async def stop(self):
        """No-op — bot lifecycle is managed externally."""
        pass

    def _resolve_user(self, recipient_max_user_id: int | None) -> UserMapping | None:
        return self._by_max.get(recipient_max_user_id)

    # ── MAX DM → TG bot ─────────────────────────────────────────────────────

    async def handle_incoming(
        self,
        sender_id: int,
        sender_name: str,
        chat_id: int,
        msg_id: str,
        text: str | None,
        recipient_max_user_id: int | None = None,
        event_type: str = "text",
        media_list: list[tuple[str, MediaInfo]] | None = None,
        formatting: list[dict] | None = None,
        content_incomplete: bool = False,
        revision: int | None = None,
    ):
        user = self._resolve_user(recipient_max_user_id)
        if not user:
            log.warning("DM from %s: can't determine recipient (max_uid=%s)",
                        sender_name, recipient_max_user_id)
            return DeliveryStatus.SKIPPED

        tg_owner = user.telegram_user_id
        success = DeliveryStatus.PARTIAL if content_incomplete else DeliveryStatus.CONFIRMED
        if content_incomplete:
            log.warning("Incomplete MAX DM attachment download: chat=%s id=%s", chat_id, msg_id)

        try:
            sender = TelegramSender(self.bot, tg_owner)
            context = DmContext(max_user_id=sender_id, max_chat_id=chat_id,
                                max_msg_id=msg_id, sender_name=sender_name, max_account_id=user.max_user_id)
            if event_type == "delete":
                with self.journal.attempt("max-dm-to-tg", chat_id, tg_owner, msg_id, "delete"):
                    await sender.text(f"[{sender_name} deleted a message]")
                return DeliveryStatus.CONFIRMED
            if event_type == "media" and media_list:
                caption = f"[{sender_name}]: {text or ''}".rstrip()
                results = set()
                for index, (kind, media) in enumerate(media_list):
                    part = media.source_index if media.source_index is not None else index
                    key = ("max-dm-to-tg", chat_id, tg_owner, msg_id, f"media-{part}")
                    try:
                        with self.journal.attempt(*key):
                            mid = await sender.media(kind, media, caption if index == 0 else None)
                            self.store.store(mid, context, tg_owner_id=tg_owner)
                        results.add(success)
                    except AlreadySubmitted:
                        if self.journal.status(*key) != "confirmed":
                            results.add(DeliveryStatus.UNKNOWN)
                    except DeliveryFailed:
                        results.add(DeliveryStatus.FAILED)
                    except UnconfirmedDelivery:
                        results.add(DeliveryStatus.UNKNOWN)
                for status in (DeliveryStatus.UNKNOWN, DeliveryStatus.FAILED):
                    if status in results:
                        log.warning("DM attachments %s: chat=%s id=%s", status.value, chat_id, msg_id)
                        return status
                return success if results else DeliveryStatus.SKIPPED
            if event_type == "edit":
                display = f"[{sender_name}] ✏️: {text or '[no text]'}"
            elif event_type == "sticker":
                display = f"[{sender_name}]: [Sticker]"
            else:
                display = f"[{sender_name}]: {text or '[no text]'}"
            part = event_type
            if event_type == "edit":
                digest = hashlib.sha256(display.encode()).hexdigest()
                part = f"edit-{revision}-{digest}"
            with self.journal.attempt("max-dm-to-tg", chat_id, tg_owner, msg_id, part):
                mid = await sender.text(display)
                self.store.store(mid, context, tg_owner_id=tg_owner)
            return success
        except AlreadySubmitted:
            return DeliveryStatus.SKIPPED
        except DeliveryFailed as exc:
            log.warning("Rejected DM id=%s: %s", msg_id, exc)
            return DeliveryStatus.FAILED
        except Exception as exc:
            log.warning("Unconfirmed DM id=%s: %s", msg_id, type(exc).__name__)
            return DeliveryStatus.UNKNOWN

    # ── TG bot non-reply hint ──────────────────────────────────────────────

    async def _handle_bot_non_reply(self, client: Client, message: Message):
        await message.reply_text(
            "Чтобы переслать сообщение в MAX, ответьте (reply) "
            "на конкретное сообщение в этом чате."
        )

    # ── TG bot reply → MAX DM ───────────────────────────────────────────────

    async def _handle_bot_reply(self, client: Client, message: Message):
        try:
            reply_to = message.reply_to_message
            if not reply_to:
                return

            tg_user_id = message.from_user.id if message.from_user else None
            ctx = self.store.get(reply_to.id, tg_owner_id=tg_user_id)
            if not ctx:
                await message.reply_text(
                    "Cannot route reply: original message expired or not found."
                )
                return

            user = self._by_tg.get(tg_user_id)
            if not user:
                log.error("Bot reply from unknown TG user %s", tg_user_id)
                return

            if ctx.max_account_id != user.max_user_id:
                log.warning("Skipped DM reply after a MAX account change: TG user=%s", tg_user_id)
                return DeliveryStatus.SKIPPED
            max_user_id = user.max_user_id
            # MAX dialog IDs may differ from either participant ID.
            max_chat_id = ctx.max_chat_id

            with self.journal.attempt("tg-dm-to-max", tg_user_id, self.store.bot_id, message.id, "reply"):
                await self._send_reply(message, max_user_id, max_chat_id, ctx.max_msg_id)
            return DeliveryStatus.CONFIRMED
        except AlreadySubmitted:
            return DeliveryStatus.SKIPPED
        except DeliveryFailed as exc:
            log.warning("Rejected DM reply id=%s: %s", message.id, exc)
            return DeliveryStatus.FAILED
        except Exception as exc:
            log.warning("Unconfirmed DM reply id=%s: %s", message.id, type(exc).__name__)
            return DeliveryStatus.UNKNOWN

    async def _send_reply(self, message, max_user_id, max_chat_id, reply_to):
        media = message.document or message.video or message.audio or message.voice
        if message.photo or media:
            data = await self._download_tg_media(message)
            if not data:
                raise DeliveryFailed("Telegram attachment could not be downloaded")
            caption = message.caption or ""
            if message.photo:
                mid = await self.max_pool.send_photo(max_user_id, max_chat_id, data, caption=caption, reply_to=reply_to)
            else:
                filename = getattr(media, "file_name", None)
                if message.voice:
                    filename = "voice.ogg"
                mid = await self.max_pool.send_file(
                    max_user_id, max_chat_id, data, filename or "file",
                    media.mime_type or "application/octet-stream", caption, reply_to,
                )
        else:
            text = message.text or message.caption
            if not text:
                raise DeliveryFailed("Unsupported Telegram reply")
            mid = await self.max_pool.send_text(max_user_id, max_chat_id, text, reply_to=reply_to)
        if not mid:
            raise UnconfirmedDelivery("Missing MAX acknowledgement for DM reply")
        self.mirrors.mark_max(max_chat_id, mid)

    async def _download_tg_media(self, message: Message) -> bytes | None:
        try:
            result = await self.bot.download_media(message, in_memory=True)
            if result:
                return result.getvalue()
        except Exception as e:
            log.error("Failed to download TG media: %s", e)
        return None
