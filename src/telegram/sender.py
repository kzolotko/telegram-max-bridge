"""Telegram send operations shared by group and direct-message forwarding."""

import io

from pyrogram import enums
from pyrogram.errors import RPCError
from pyrogram.types import InputMediaAudio, InputMediaDocument, InputMediaPhoto, InputMediaVideo

from ..delivery import DeliveryFailed, UnconfirmedDelivery
from ..types import MediaInfo


class TelegramSender:
    def __init__(self, client, chat_id: int):
        if client is None:
            raise DeliveryFailed("No Telegram client for recipient")
        self.client = client
        self.chat_id = chat_id

    @staticmethod
    async def _request(request):
        try:
            return await request
        except RPCError as exc:
            if 400 <= exc.CODE < 500 and exc.CODE != 408:
                raise DeliveryFailed("Telegram rejected the request") from exc
            raise UnconfirmedDelivery("Telegram did not confirm the request") from exc
        except Exception as exc:
            raise UnconfirmedDelivery("Telegram response unavailable") from exc

    async def _send(self, request, expected=1) -> tuple[int, ...]:
        response = await self._request(request)
        messages = response if isinstance(response, list) else [response]
        ids = tuple(getattr(message, "id", None) for message in messages)
        if (len(ids) != expected or any(type(mid) is not int or mid <= 0 for mid in ids)
                or len(set(ids)) != expected
                or any(getattr(getattr(m, "chat", None), "id", None) != self.chat_id for m in messages)):
            raise UnconfirmedDelivery("Incomplete Telegram acknowledgement")
        return ids

    async def text(self, text: str, **options) -> int:
        ids = await self._send(self.client.send_message(self.chat_id, text, **options))
        return ids[0]

    @staticmethod
    def _buffer(item: MediaInfo):
        buf = io.BytesIO(item.data)
        buf.name = item.filename
        return buf

    async def media(self, kind: str, item: MediaInfo, caption: str | None, **options) -> int:
        send = {"photo": self.client.send_photo, "video": self.client.send_video,
                "audio": self.client.send_audio, "file": self.client.send_document}[kind]
        ids = await self._send(send(self.chat_id, self._buffer(item), caption=caption, **options))
        return ids[0]

    async def album(self, items: list[MediaInfo], captions: list[str], mode, reply_to) -> tuple[int, ...]:
        inputs = []
        for i, item in enumerate(items):
            kind = item.mime_type.partition("/")[0]
            cls = {"image": InputMediaPhoto, "audio": InputMediaAudio,
                   "video": InputMediaVideo}.get(kind, InputMediaDocument)
            inputs.append(cls(self._buffer(item), caption=captions[i],
                              parse_mode=mode if not i else enums.ParseMode.DISABLED))
        return await self._send(self.client.send_media_group(
            self.chat_id, inputs, reply_to_message_id=reply_to,
        ), len(inputs))

    async def edit(self, mid: int, text: str, mode):
        ids = await self._send(self.client.edit_message_text(self.chat_id, mid, text, parse_mode=mode))
        if ids != (mid,):
            raise UnconfirmedDelivery("Telegram acknowledged a different edit")

    async def delete(self, ids: list[int]):
        count = await self._request(self.client.delete_messages(self.chat_id, ids))
        if type(count) is not int or count != len(ids):
            raise UnconfirmedDelivery("Telegram did not confirm all deletions")

    async def react(self, mid: int, emoji: str | None):
        if await self._request(self.client.send_reaction(self.chat_id, mid, emoji or "")) is not True:
            raise UnconfirmedDelivery("Telegram did not confirm reaction")
