import logging
from contextlib import nullcontext

from pyrogram import enums as tg_enums

from ..bridge_state import BridgeState
from ..config import ConfigLookup
from ..delivery import AlreadySubmitted, DeliveryFailed, DeliveryStatus, MissingTarget, PartialDelivery, UnconfirmedDelivery
from ..max.client_pool import MaxClientPool
from ..message_store import MessageStore
from ..telegram.client_pool import TelegramClientPool
from ..telegram.sender import TelegramSender
from ..types import BridgeEvent
from .formatting import (MIRROR_MARKER, echo_marker, internal_to_max_elements,
                         internal_to_tg_html, prepend_sender_name_fmt)
from .mirror_tracker import MirrorTracker

log = logging.getLogger("bridge.core")
_MUTATIONS = {"edit", "reaction", "delete"}
_FILES = {"video", "file", "audio"}


class Bridge:
    def __init__(self, lookup: ConfigLookup, message_store: MessageStore,
                 tg_pool: TelegramClientPool, max_pool: MaxClientPool,
                 mirror_tracker: MirrorTracker, bridge_state: BridgeState | None = None,
                 bot_client=None, bot_groups: set[int] | None = None, bot_user_id: int | None = None):
        self.lookup = lookup
        self.store = message_store
        self.tg_pool = tg_pool
        self.max_pool = max_pool
        self.mirrors = mirror_tracker
        self.state = bridge_state
        self.bot_client = bot_client
        self.bot_id = bot_user_id
        self.bot_groups = bot_groups or set()

    async def handle_event(self, event: BridgeEvent) -> DeliveryStatus:
        if self.state and not self.state.should_forward(event.bridge_entry.name):
            return DeliveryStatus.SKIPPED
        try:
            entry = event.bridge_entry
            if event.direction == "tg-to-max":
                forward = self._tg_to_max
                chat = entry.telegram_chat_id
                account = event.source_tg_account_id or entry.user.telegram_user_id
            elif event.direction == "max-to-tg":
                forward = self._max_to_tg
                chat, account = entry.max_chat_id, entry.user.max_user_id
            else:
                raise MissingTarget("unknown direction")
            attempt = nullcontext()
            if event.event_type not in _MUTATIONS and event.source_msg_id is not None:
                attempt = self.store.journal.attempt(event.direction, chat, account,
                                                     event.source_msg_id, "create")
            with attempt:
                await forward(event)
                if event.content_incomplete or (event.event_type in _FILES | {"photo"} and not event.media):
                    raise PartialDelivery()
        except PartialDelivery:
            log.warning("Partial %s %s id=%s: source media unavailable", event.direction, event.event_type, event.source_msg_id)
            return DeliveryStatus.PARTIAL
        except AlreadySubmitted:
            log.info("Skipped previously submitted %s id=%s", event.direction, event.source_msg_id)
            return DeliveryStatus.SKIPPED
        except MissingTarget as exc:
            log.info("Skipped %s %s id=%s: %s", event.direction, event.event_type, event.source_msg_id, exc)
            return DeliveryStatus.SKIPPED
        except UnconfirmedDelivery as exc:
            log.warning("Unconfirmed %s %s id=%s: %s", event.direction, event.event_type, event.source_msg_id, exc)
            return DeliveryStatus.UNKNOWN
        except DeliveryFailed as exc:
            log.warning("Rejected %s %s id=%s: %s", event.direction, event.event_type, event.source_msg_id, exc)
            return DeliveryStatus.FAILED
        except Exception as exc:
            log.error("Error %s %s id=%s: %s", event.direction, event.event_type,
                      event.source_msg_id, type(exc).__name__, exc_info=True)
            return DeliveryStatus.UNKNOWN

        log.info("Forwarded %s %s (%s)", event.direction, event.event_type, event.bridge_entry.name)
        if self.state:
            self.state.record_confirmation(event.direction)
        return DeliveryStatus.CONFIRMED

    @staticmethod
    def _body(event, matched):
        text = event.text or ("[Sticker]" if event.event_type == "sticker" else "")
        if matched:
            return text, event.formatting
        return prepend_sender_name_fmt(event.sender_display_name, text, event.formatting)

    async def _tg_to_max(self, event):
        entry = event.bridge_entry
        tg_chat, max_chat = entry.telegram_chat_id, entry.max_chat_id
        observer = event.source_tg_account_id or entry.user.telegram_user_id
        matched = self.lookup.get_bridge_by_tg(tg_chat, event.sender_user_id)
        account = (matched or entry).user.max_user_id
        text, fmt = self._body(event, matched)
        elements = internal_to_max_elements(fmt) or None

        def target(mid):
            return self.store.get_max_msg_id(tg_chat, int(mid), max_chat, tg_account_id=observer) if mid is not None else None

        kind = event.event_type
        if kind in _MUTATIONS:
            mid = target({"reaction": event.source_msg_id, "edit": event.edit_source_msg_id,
                          "delete": event.delete_source_msg_id}[kind])
            if mid is None:
                raise MissingTarget("missing Telegram mapping for account")
            if kind == "reaction":
                self.mirrors.mark_max_reaction(max_chat, account, mid, event.reaction_emoji)
                await self.max_pool.react(account, max_chat, mid, event.reaction_emoji)
            else:
                owner = self.store.max_sender(tg_chat, max_chat, mid)
                if owner is None:
                    raise MissingTarget("unknown MAX sender for mutation")
                if kind == "edit":
                    await self.max_pool.edit_text(owner, max_chat, mid, text, elements=elements)
                else:
                    await self.max_pool.delete_msg(owner, max_chat, mid)
            return

        reply_to = target(event.reply_to_source_msg_id)
        if event.reply_to_source_msg_id is not None and reply_to is None:
            log.info("Forwarding without an unresolved reply target: direction=%s id=%s",
                     event.direction, event.source_msg_id)
        media = event.media
        if kind == "media_group" and event.media_list:
            mid = await self.max_pool.send_media_multi(account, max_chat, event.media_list,
                                                       text, reply_to, elements=elements)
        elif kind == "photo" and media:
            mid = await self.max_pool.send_photo(account, max_chat, media.data, media.filename, text, reply_to)
        elif kind in _FILES and media:
            mid = await self.max_pool.send_file(account, max_chat, media.data, media.filename,
                                               media.mime_type, text, reply_to)
        else:
            if kind in _FILES or kind == "photo":
                text = f"{text}\n[{kind.capitalize()} — media download failed]".strip()
                elements = None
            elif kind not in ("text", "sticker"):
                raise MissingTarget("unsupported or empty event")
            mid = await self.max_pool.send_text(account, max_chat, text, reply_to, elements=elements)
        if not mid:
            raise UnconfirmedDelivery("missing MAX message ID")
        self.mirrors.mark_max(max_chat, mid)
        if event.source_msg_id is not None:
            ids = [int(i) for i in event.source_msg_ids] if event.source_msg_ids else [int(event.source_msg_id)]
            self.store.store(tg_chat, ids[0], max_chat, mid, ids,
                             tg_account_id=observer, max_account_id=account)

    async def _max_to_tg(self, event):
        entry = event.bridge_entry
        tg_chat, max_chat = entry.telegram_chat_id, entry.max_chat_id
        matched = self.lookup.get_bridge_by_max(max_chat, event.sender_user_id)
        account = (matched or entry).user.telegram_user_id
        if not matched and self.bot_client and tg_chat in self.bot_groups:
            account = self.bot_id
        kind = event.event_type
        max_id = event.source_msg_id
        if kind in ("edit", "delete"):
            max_id = event.edit_source_msg_id if kind == "edit" else event.delete_source_msg_id
            account = self.store.telegram_owner(tg_chat, max_chat, max_id)
            if account is None:
                raise MissingTarget("unknown Telegram account for mutation")
        client = self.bot_client if account == self.bot_id else self.tg_pool.get_client(account)
        sender = TelegramSender(client, tg_chat)
        if account is None:
            raise DeliveryFailed("No Telegram account for recipient")

        def target(mid):
            return self.store.get_tg_msg_id(max_chat, str(mid), tg_chat, tg_account_id=account) if mid is not None else None

        text, fmt = self._body(event, matched)
        body = internal_to_tg_html(text, fmt) if fmt else text
        mode = tg_enums.ParseMode.HTML if fmt else tg_enums.ParseMode.DISABLED
        if kind in _MUTATIONS:
            mid = target(max_id)
            if mid is None:
                raise MissingTarget("missing Telegram mapping for account")
            if kind == "edit":
                await sender.edit(mid, MIRROR_MARKER + body, mode)
            elif kind == "delete":
                ids = self.store.get_tg_msg_ids(max_chat, str(max_id), tg_chat, tg_account_id=account)
                if not ids:
                    raise MissingTarget("ambiguous Telegram album mapping")
                await sender.delete(ids)
            else:
                self.mirrors.mark_tg_reaction(tg_chat, account, mid, event.reaction_emoji)
                await sender.react(mid, event.reaction_emoji)
            return

        def marker(first=True):
            if max_id is None:
                return MIRROR_MARKER
            token = self.store.new_echo(tg_chat, account, max_chat, str(max_id), first)
            return echo_marker(token)

        reply_to = target(event.reply_to_source_msg_id)
        if event.reply_to_source_msg_id is not None and reply_to is None:
            log.info("Forwarding without an unresolved reply target: direction=%s id=%s",
                     event.direction, event.source_msg_id)
        options = dict(parse_mode=mode, reply_to_message_id=reply_to)
        if kind == "media_group" and event.media_list:
            captions = [marker(i == 0) + (body if i == 0 else "") for i in range(len(event.media_list))]
            ids = await sender.album(event.media_list, captions, mode, reply_to)
        elif kind in _FILES or kind == "photo":
            if event.media:
                ids = [await sender.media(kind, event.media, marker() + body, **options)]
            else:
                fallback = f"{text}\n[{kind.capitalize()} — media unavailable]".strip()
                ids = [await sender.text(marker() + fallback, reply_to_message_id=reply_to,
                                         parse_mode=tg_enums.ParseMode.DISABLED)]
        elif kind in ("text", "sticker"):
            ids = [await sender.text(marker() + body, **options)]
        else:
            raise MissingTarget("unsupported or empty event")
        for mid in ids:
            self.mirrors.mark_tg(tg_chat, account, mid)
        if max_id is not None:
            self.store.store(tg_chat, ids[0], max_chat, str(max_id), list(ids), tg_account_id=account)
