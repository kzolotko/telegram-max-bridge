import asyncio
import logging
import time
from typing import Callable, Awaitable

from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.handlers import MessageHandler, EditedMessageHandler, DeletedMessagesHandler, RawUpdateHandler
from pyrogram.raw.types import UpdateMessageReactions, PeerChannel, PeerChat, ReactionEmoji

from ..bridge.formatting import MIRROR_MARKER, tg_entities_to_internal
from ..bridge.mirror_tracker import MirrorTracker
from ..config import ConfigLookup
from ..bridge_state import BridgeState
from ..message_store import MessageStore
from ..dedup import SeenIds
from ..types import AppConfig, BridgeEvent, MediaInfo, UserMapping

# Delay (seconds) to wait for more album messages after the last received one.
_ALBUM_FLUSH_DELAY = 0.8

log = logging.getLogger("bridge.tg.listener")


class TelegramListener:
    """Listens for messages in Telegram using a user account.

    Reuses an already-started Pyrogram *client* from the pool — the pool
    manages its lifecycle, so start/stop here are no-ops for the client.
    """

    def __init__(
        self,
        config: AppConfig,
        lookup: ConfigLookup,
        mirror_tracker: MirrorTracker,
        on_event: Callable[[BridgeEvent], Awaitable[None]],
        client: Client,
        user: UserMapping,
        bot_user_id: int | None = None,
        remap_bot_msg: Callable[[int, int], None] | None = None,
        message_store: MessageStore | None = None,
        bridge_state: BridgeState | None = None,
    ):
        self.config = config
        self.lookup = lookup
        self.mirrors = mirror_tracker
        self.on_event = on_event
        self.client = client
        self.user = user
        self._bot_user_id: int | None = bot_user_id
        self._remap_bot_msg = remap_bot_msg
        self._store = message_store
        self._state = bridge_state
        self._history_task: asyncio.Task | None = None
        # Duplicate suppression: Telegram redelivers unacknowledged updates
        # when the connection degrades and Pyrogram dispatches every copy,
        # which used to mirror one TG message to MAX several times.
        self._seen = SeenIds(f"tg:{user.name}")
        # Cache: tg_msg_id → chat_id, for delete events in regular groups
        # where Pyrogram does not include chat info in the callback.
        self._msg_chat_cache: dict[int, int] = {}
        self._MSG_CACHE_MAX = 10_000
        # Album (media group) buffering: group_id → buffered state
        self._album_buffer: dict[str, dict] = {}
        self._album_tasks: dict[str, asyncio.Task] = {}
        # Reaction cache: (chat_id, msg_id) → last known "chosen" emoji (or None)
        # Used to detect changes and avoid sending duplicate/empty reaction syncs.
        self._reaction_cache: dict[tuple[int, int], str | None] = {}
        # TG user IDs that belong to bridge accounts (including the bot).
        # Any message arriving from one of these accounts is likely a mirror
        # sent by the bridge.  Used to handle a race condition where the TG
        # update arrives before bridge.py finishes calling mark_tg().
        bridge_ids: set[int] = {
            entry.user.telegram_user_id for entry in config.bridges
        }
        if bot_user_id is not None:
            bridge_ids.add(bot_user_id)
        self._bridge_tg_user_ids: frozenset[int] = frozenset(bridge_ids)

    async def start(self) -> int:
        started_at = time.time()
        chat_ids = self.lookup.get_tg_chat_ids_for_user(self.user.telegram_user_id)
        chat_filter = filters.chat(chat_ids)

        self.client.add_handler(MessageHandler(self._handle_message, chat_filter))
        self.client.add_handler(EditedMessageHandler(self._handle_edited_message, chat_filter))
        # DeletedMessagesHandler registered WITHOUT chat filter: in regular
        # (non-super) groups Pyrogram does not attach chat info to deleted
        # messages, so filters.chat() would never match and the handler
        # would never fire. We filter manually inside using _msg_chat_cache.
        self.client.add_handler(DeletedMessagesHandler(self._handle_deleted_messages))
        # RawUpdateHandler for reactions — in group -1 so it runs BEFORE
        # other handlers and independently (Pyrogram processes groups in order,
        # calling at most one handler per group).
        self.client.add_handler(RawUpdateHandler(self._handle_raw_update), group=-1)

        me = await self.client.get_me()
        if chat_ids and self._store is not None:
            self._history_task = asyncio.create_task(self._watch_history(chat_ids, started_at))
        log.info("Started for %s as @%s (ID: %d)", self.user.name, me.username, me.id)
        return me.id

    async def stop(self):
        if self._history_task:
            self._history_task.cancel()
            await asyncio.gather(self._history_task, return_exceptions=True)

    async def _watch_history(self, chat_ids: list[int], started_at: float):
        from pyrogram.errors import FloodWait

        cursors: dict[int, int] = {}
        interval = 30
        while True:
            await asyncio.sleep(interval)
            interval = 30
            for chat_id in chat_ids:
                try:
                    newest = await self._check_history(chat_id, cursors.get(chat_id, 0), started_at)
                    if chat_id not in cursors:
                        log.info("Telegram history check ready: chat=%s latest_id=%s", chat_id, newest)
                    cursors[chat_id] = newest
                except FloodWait as exc:
                    interval = max(interval, exc.value)
                    break
                except Exception as exc:
                    log.warning("Telegram history check failed: chat=%s error=%s", chat_id, type(exc).__name__)

    async def _check_history(self, chat_id: int, cursor: int, started_at: float) -> int:
        """Recover new text absent from the live handler, oldest first."""
        entry = self.lookup.get_primary_by_tg(chat_id)
        cutoff = max(started_at, time.time() - MessageStore.TTL_SECONDS)
        pending = []
        newest = cursor
        offset = 0
        while True:
            page = [msg async for msg in self.client.get_chat_history(chat_id, limit=20, offset_id=offset)]
            if not page:
                break
            newest = max(newest, page[0].id)
            for msg in page:
                if msg.id <= cursor or msg.date.timestamp() < cutoff:
                    break
                if msg.text and not msg.text.startswith(MIRROR_MARKER):
                    pending.append(msg)
            if page[-1].id <= cursor or page[-1].date.timestamp() < cutoff or len(page) < 20:
                break
            offset = page[-1].id

        for msg in reversed(pending):
            if self._state and (not self._state.should_forward(entry.name)
                                or msg.date.timestamp() <= self._state.last_resume(entry.name)):
                continue
            if ("msg", chat_id, msg.id) in self._seen:
                continue
            if msg.from_user and msg.from_user.id == self._bot_user_id:
                continue
            if self._store.get_max_msg_id(chat_id, msg.id, entry.max_chat_id):
                continue
            log.info("Recovering Telegram text from history: chat=%s id=%s", chat_id, msg.id)
            await self._handle_message(self.client, msg)
            if self._store.get_max_msg_id(chat_id, msg.id, entry.max_chat_id):
                log.info("MAX confirmed recovered Telegram text: chat=%s id=%s", chat_id, msg.id)
        return newest

    async def _handle_message(self, client: Client, message: Message):
        try:
            # Redelivery guard — must run before any await so two dispatcher
            # tasks handling the same redelivered update cannot both pass.
            if self._seen.seen(("msg", message.chat.id, message.id)):
                return

            # MirrorTracker check (works reliably for supergroups)
            if self.mirrors.is_tg_mirror(message.id):
                log.debug("TG msg %s → is mirror (tracker), skipping", message.id)
                return

            # MIRROR_MARKER check (works for regular groups where msg IDs
            # differ per user — the marker is embedded in the text itself)
            msg_text = message.text or message.caption or ""
            if msg_text.startswith(MIRROR_MARKER):
                log.debug("TG msg %s → has mirror marker, skipping", message.id)
                # In regular groups, bot and user see different msg IDs.
                # Store user-perspective ID so replies to bot messages resolve.
                if (self._remap_bot_msg
                        and message.from_user
                        and message.from_user.id == self._bot_user_id):
                    await asyncio.sleep(2.0)
                    self._remap_bot_msg(message.chat.id, message.id)
                return

            # Late-check for bridge accounts: a TG update can arrive at this
            # listener before bridge.py finishes calling mark_tg() — notably
            # during media uploads where send_photo/send_video involves multiple
            # internal awaits.  Yielding once lets the bridge task complete and
            # call mark_tg() so the re-check below can suppress the echo.
            sender_id_peek = message.from_user.id if message.from_user else None
            if sender_id_peek in self._bridge_tg_user_ids:
                # Give the bridge task time to call mark_tg() after send_photo/
                # send_video completes.  Photo uploads can take several hundred
                # milliseconds; 2 s is a comfortable upper bound even on slow
                # connections while still suppressing the echo reliably.
                # This delay ONLY applies to messages from bridge accounts, which
                # in production are exclusively bridge-forwarded (echo) messages,
                # so it has no impact on real user message latency.
                await asyncio.sleep(2.0)
                if self.mirrors.is_tg_mirror(message.id):
                    log.debug("TG msg %s → mirror (late check), skipping", message.id)
                    return
                if msg_text.startswith(MIRROR_MARKER):
                    if (self._remap_bot_msg
                            and message.from_user
                            and message.from_user.id == self._bot_user_id):
                        self._remap_bot_msg(message.chat.id, message.id)
                    return
                # Bot messages without MIRROR_MARKER (e.g. non-first media
                # group items where only the first item gets a caption).
                # Skip to prevent echo back to MAX.
                if (message.from_user
                        and message.from_user.id == self._bot_user_id):
                    log.debug("TG msg %s → bot msg without marker, skipping", message.id)
                    return

            bridge_entry = self.lookup.get_primary_by_tg(message.chat.id)
            if not bridge_entry:
                return

            sender_name = self._get_sender_name(message)
            sender_id = message.from_user.id if message.from_user else None

            # reply_to_message_id is always populated for reply messages.
            # reply_to_message (full object) may be None if Pyrogram didn't
            # fetch it, so use the ID attribute directly.
            reply_to = message.reply_to_message_id
            if reply_to is None and message.reply_to_message:
                reply_to = message.reply_to_message.id

            # Album (media group): buffer and flush after a short delay
            if message.media_group_id:
                await self._buffer_album(message, bridge_entry, sender_name, sender_id, reply_to)
                self._cache_msg_chat(message.id, message.chat.id)
                return

            if message.photo:
                media = await self._download_media(message)
                cap_fmt = tg_entities_to_internal(
                    message.caption or "", message.caption_entities,
                )
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="photo",
                    text=message.caption,
                    media=media,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                    formatting=cap_fmt or None,
                ))
            elif message.video or message.animation:
                media = await self._download_media(message)
                cap_fmt = tg_entities_to_internal(
                    message.caption or "", message.caption_entities,
                )
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="video",
                    text=message.caption,
                    media=media,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                    formatting=cap_fmt or None,
                ))
            elif message.document:
                media = await self._download_media(message)
                if media:
                    media.filename = message.document.file_name or media.filename
                cap_fmt = tg_entities_to_internal(
                    message.caption or "", message.caption_entities,
                )
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="file",
                    text=message.caption,
                    media=media,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                    formatting=cap_fmt or None,
                ))
            elif message.audio or message.voice:
                media = await self._download_media(message)
                cap_fmt = tg_entities_to_internal(
                    message.caption or "", message.caption_entities,
                )
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="audio",
                    text=message.caption,
                    media=media,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                    formatting=cap_fmt or None,
                ))
            elif message.sticker:
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="sticker",
                    text=f"[Sticker: {message.sticker.emoji or ''}]",
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                ))
            elif message.poll:
                poll_text = self._format_poll(message.poll)
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="text",
                    text=poll_text,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                ))
            elif message.text:
                text_fmt = tg_entities_to_internal(message.text, message.entities)
                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name=sender_name,
                    sender_user_id=sender_id,
                    event_type="text",
                    text=message.text,
                    reply_to_source_msg_id=reply_to,
                    source_msg_id=message.id,
                    formatting=text_fmt or None,
                ))
            # Cache msg_id → chat_id for delete lookup in regular groups
            self._cache_msg_chat(message.id, message.chat.id)
        except Exception as e:
            log.error("Error handling message: %s", e)

    def _cache_msg_chat(self, msg_id: int, chat_id: int):
        """Store msg_id → chat_id mapping for delete resolution in regular groups."""
        self._msg_chat_cache[msg_id] = chat_id
        if len(self._msg_chat_cache) > self._MSG_CACHE_MAX:
            # Evict oldest 10% of entries (dict preserves insertion order)
            evict = self._MSG_CACHE_MAX // 10
            for key in list(self._msg_chat_cache.keys())[:evict]:
                del self._msg_chat_cache[key]

    # ── Album buffering ───────────────────────────────────────────────────────

    async def _buffer_album(
        self,
        message: Message,
        bridge_entry,
        sender_name: str,
        sender_id: int | None,
        reply_to: int | None,
    ):
        """Buffer an album message and schedule a flush after _ALBUM_FLUSH_DELAY."""
        group_id = message.media_group_id
        if group_id not in self._album_buffer:
            self._album_buffer[group_id] = {
                "messages": [],
                "bridge_entry": bridge_entry,
                "sender_name": sender_name,
                "sender_id": sender_id,
                "reply_to": reply_to,
            }
        self._album_buffer[group_id]["messages"].append(message)

        # Cancel previous flush task and reschedule so the timer resets
        # each time a new album message arrives.
        old_task = self._album_tasks.get(group_id)
        if old_task and not old_task.done():
            old_task.cancel()
        self._album_tasks[group_id] = asyncio.ensure_future(
            self._flush_album(group_id)
        )

    async def _flush_album(self, group_id: str):
        """Wait _ALBUM_FLUSH_DELAY, then emit a single media_group BridgeEvent."""
        try:
            await asyncio.sleep(_ALBUM_FLUSH_DELAY)
        except asyncio.CancelledError:
            return  # another message arrived; rescheduled above

        data = self._album_buffer.pop(group_id, None)
        self._album_tasks.pop(group_id, None)
        if not data:
            return

        messages = sorted(data["messages"], key=lambda m: m.id)
        bridge_entry = data["bridge_entry"]
        sender_name  = data["sender_name"]
        sender_id    = data["sender_id"]
        reply_to     = data["reply_to"]

        # Download all media and pick caption from whichever message has it
        media_list: list[MediaInfo] = []
        caption: str | None = None
        caption_entities = None

        for msg in messages:
            if caption is None and (msg.caption or msg.text):
                caption = msg.caption or msg.text
                caption_entities = msg.caption_entities or msg.entities

            media = await self._download_media(msg)
            if media:
                media_list.append(media)

        if not media_list:
            log.warning("Album %s: all downloads failed, skipping", group_id)
            return

        fmt = tg_entities_to_internal(caption or "", caption_entities)

        await self.on_event(BridgeEvent(
            direction="tg-to-max",
            bridge_entry=bridge_entry,
            sender_display_name=sender_name,
            sender_user_id=sender_id,
            event_type="media_group",
            text=caption,
            media_list=media_list,
            reply_to_source_msg_id=reply_to,
            source_msg_id=messages[0].id,  # first message ID for store mapping
            source_msg_ids=[m.id for m in messages],
            formatting=fmt or None,
        ))
        log.debug("Flushed album %s: %d media items", group_id, len(media_list))

    # ── Poll formatting ───────────────────────────────────────────────────────

    @staticmethod
    def _format_poll(poll) -> str:
        """Convert a Telegram Poll to a readable text representation."""
        lines = [f"📊 {poll.question}"]
        labels = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        for i, opt in enumerate(poll.options):
            prefix = labels[i] if i < len(labels) else str(i + 1)
            lines.append(f"  {prefix}) {opt.text}")
        if poll.allows_multiple_answers:
            lines.append("  _(multiple answers allowed)_")
        if getattr(poll, "is_anonymous", True):
            lines.append("  _(anonymous)_")
        return "\n".join(lines)

    # ── Reaction raw update handler ───────────────────────────────────────────

    async def _handle_raw_update(self, client: Client, update, users, chats):
        """Catch UpdateMessageReactions from Pyrogram raw updates."""
        try:
            if not isinstance(update, UpdateMessageReactions):
                return

            chat_id = self._peer_to_chat_id(update.peer)
            if chat_id is None:
                return

            bridge_entry = self.lookup.get_primary_by_tg(chat_id)
            if not bridge_entry:
                return

            msg_id = update.msg_id

            our_emoji: str | None = None
            for rc in update.reactions.results:
                if rc.chosen_order is not None and isinstance(rc.reaction, ReactionEmoji):
                    our_emoji = rc.reaction.emoticon
                    break

            cache_key = (chat_id, msg_id)
            prev_emoji = self._reaction_cache.get(cache_key)

            if our_emoji == prev_emoji:
                return  # no change

            # Echo suppression — skip reactions the bridge itself set
            if self.mirrors.is_tg_reaction_mirror(msg_id, our_emoji):
                self._reaction_cache[cache_key] = our_emoji
                return

            # Skip initial None → None (no reaction existed, none added)
            if prev_emoji is None and our_emoji is None:
                return

            self._reaction_cache[cache_key] = our_emoji

            await self.on_event(BridgeEvent(
                direction="tg-to-max",
                bridge_entry=bridge_entry,
                sender_display_name=self.user.name,
                sender_user_id=self.user.telegram_user_id,
                event_type="reaction",
                source_msg_id=msg_id,
                reaction_emoji=our_emoji,  # None = remove
            ))
        except Exception as e:
            log.error("Error handling raw reaction update: %s", e, exc_info=True)

    @staticmethod
    def _peer_to_chat_id(peer) -> int | None:
        """Convert a raw Peer object to a Pyrogram-style chat_id integer."""
        if isinstance(peer, PeerChannel):
            return int(f"-100{peer.channel_id}")
        if isinstance(peer, PeerChat):
            return -peer.chat_id
        if hasattr(peer, "user_id"):
            return peer.user_id
        return None

    async def _handle_edited_message(self, client: Client, message: Message):
        try:
            # Same message can legitimately be edited many times, so the key
            # carries the revision: edit timestamp plus the new text.
            edit_rev = int(message.edit_date.timestamp()) if message.edit_date else 0
            if self._seen.seen((
                "edit", message.chat.id, message.id, edit_rev,
                hash(message.text or message.caption or ""),
            )):
                return

            if self.mirrors.is_tg_mirror(message.id):
                return

            msg_text = message.text or message.caption or ""
            if msg_text.startswith(MIRROR_MARKER):
                return

            bridge_entry = self.lookup.get_primary_by_tg(message.chat.id)
            if not bridge_entry:
                return

            sender_name = self._get_sender_name(message)
            sender_id = message.from_user.id if message.from_user else None

            edit_text = message.text or message.caption or ""
            edit_entities = message.entities if message.text else message.caption_entities
            edit_fmt = tg_entities_to_internal(edit_text, edit_entities)

            await self.on_event(BridgeEvent(
                direction="tg-to-max",
                bridge_entry=bridge_entry,
                sender_display_name=sender_name,
                sender_user_id=sender_id,
                event_type="edit",
                text=edit_text or None,
                edit_source_msg_id=message.id,
                source_msg_id=message.id,
                formatting=edit_fmt or None,
            ))
        except Exception as e:
            log.error("Error handling edited message: %s", e)

    async def _handle_deleted_messages(self, client: Client, messages: list[Message]):
        try:
            for message in messages:
                # Supergroups provide chat in the event; regular groups don't.
                # Fall back to the local msg→chat cache populated on new messages.
                chat_id = message.chat.id if message.chat else \
                          self._msg_chat_cache.get(message.id)
                if not chat_id:
                    log.debug("TG delete: no chat_id for msg %s — not in cache, skipping", message.id)
                    continue
                bridge_entry = self.lookup.get_primary_by_tg(chat_id)
                if not bridge_entry:
                    continue

                if self._seen.seen(("del", chat_id, message.id)):
                    continue

                await self.on_event(BridgeEvent(
                    direction="tg-to-max",
                    bridge_entry=bridge_entry,
                    sender_display_name="Unknown",
                    event_type="delete",
                    delete_source_msg_id=message.id,
                    source_msg_id=message.id,
                ))
        except Exception as e:
            log.error("Error handling deleted messages: %s", e)

    def _get_sender_name(self, message: Message) -> str:
        if message.from_user:
            parts = [message.from_user.first_name]
            if message.from_user.last_name:
                parts.append(message.from_user.last_name)
            return " ".join(parts)
        return "Unknown"

    async def _download_media(self, message: Message) -> MediaInfo | None:
        try:
            # download_media with in_memory=True returns a BytesIO object directly.
            result = await self.client.download_media(message, in_memory=True)
            if not result:
                return None
            data = result.getvalue()
            if not data:
                return None

            filename = "file"
            mime_type = "application/octet-stream"

            if message.photo:
                filename = f"photo_{message.photo.file_unique_id}.jpg"
                mime_type = "image/jpeg"
            elif message.video:
                filename = message.video.file_name or f"video_{message.video.file_unique_id}.mp4"
                mime_type = message.video.mime_type or "video/mp4"
            elif message.animation:
                filename = message.animation.file_name or f"anim_{message.animation.file_unique_id}.mp4"
                mime_type = message.animation.mime_type or "video/mp4"
            elif message.document:
                filename = message.document.file_name or "document"
                mime_type = message.document.mime_type or "application/octet-stream"
            elif message.audio:
                filename = message.audio.file_name or "audio.mp3"
                mime_type = message.audio.mime_type or "audio/mpeg"
            elif message.voice:
                filename = "voice.ogg"
                mime_type = "audio/ogg"

            return MediaInfo(data=data, filename=filename, mime_type=mime_type)
        except Exception as e:
            log.error("Failed to download media: %s", e)
            return None
