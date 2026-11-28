import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.bridge.mirror_tracker import MirrorTracker
from src.bridge.routing import ConfigLookup
from src.delivery import DeliveryStatus
from src.storage.journal import DeliveryJournal
from src.bridge.dm import DmBridge
from src.storage.dm import DmStore
from src.max.bridge_client import BridgeMaxClient, ChatInfo
from src.max.listener import MaxListener
from src.types import AppConfig, BridgeEntry, MediaInfo, UserMapping


@pytest.fixture
def users():
    return [UserMapping("first", 11, 21), UserMapping("second", 12, 22)]


def listener(users, index=0):
    entries = [BridgeEntry("family", -42, 700, u) for u in users]
    cfg = AppConfig(1, "h", users, entries)
    lst = MaxListener(cfg, ConfigLookup(cfg), MirrorTracker(), AsyncMock(), users[index], on_dm=AsyncMock())
    lst.client = AsyncMock()
    lst._name_cache.update({21: "user", 22: "other", 98: "outside"})
    return lst


def packet(chat, source=98):
    return {"opcode": 128, "payload": {"chatId": chat, "message": {"sender": source, "id": 75, "text": "x"}}}


@pytest.mark.parametrize("info", [ChatInfo("CHAT"), ChatInfo("CHANNEL"), None, TimeoutError()])
async def test_unconfigured_group_or_unknown_never_becomes_a_dm(users, info):
    lst = listener(users)
    if isinstance(info, Exception):
        lst.client.chat_info.side_effect = info
    else:
        lst.client.chat_info.return_value = info
    await lst._handle_message(packet(999))
    lst.on_dm.assert_not_awaited()
    lst.on_event.assert_not_awaited()


async def test_configured_group_routes_only_on_primary(users):
    for index in (0, 1):
        lst = listener(users, index)
        await lst._handle_message(packet(700))
        assert lst.on_event.await_count == (1 if index == 0 else 0)
        lst.client.chat_info.assert_not_called()
        lst.on_dm.assert_not_called()


@pytest.mark.parametrize("sender,participants,recipient", [
    (98, {21, 98}, 21), (21, {21, 22}, 22), (21, {21, 98}, 21),
])
async def test_confirmed_dialog_recipient_uses_participants(users, sender, participants, recipient):
    lst = listener(users)
    lst.client.chat_info.return_value = ChatInfo("DIALOG", frozenset(participants))
    await lst._handle_message(packet(999, sender))
    kwargs = lst.on_dm.await_args.kwargs
    assert (kwargs["recipient_max_user_id"], kwargs["chat_id"]) == (recipient, 999)
    lst.on_event.assert_not_called()


async def test_metadata_requires_exact_chat_and_type():
    client = object.__new__(BridgeMaxClient)
    client._inner = SimpleNamespace(chats=[], channels=[], dialogs=[])
    good = {"id": 999, "type": "DIALOG", "participants": {"21": 0, "22": 0}}
    client.invoke_method = AsyncMock(side_effect=[
        {"payload": {"chats": [dict(good, id=998)]}}, {"payload": {"chats": [good, good]}},
        {"payload": {"chats": [good]}},
    ])
    assert await client.chat_info(999) is None
    assert await client.chat_info(999) is None
    assert await client.chat_info(999) == ChatInfo("DIALOG", frozenset({21, 22}))


async def test_every_dm_part_retains_reply_context_and_ambiguous_part_is_not_repeated(users):
    conn = sqlite3.connect(":memory:")
    store = DmStore(conn, 101)
    store.start()
    try:
        bot = AsyncMock()
        pool = AsyncMock()
        bridge = DmBridge(bot, pool, MirrorTracker(), store, users, DeliveryJournal(conn))
        args = dict(sender_id=98, sender_name="sender", chat_id=999, msg_id="75", text="caption", event_type="media",
                    media_list=[("photo", MediaInfo(b"a", "a", "image/jpeg", 1)),
                                ("video", MediaInfo(b"b", "b", "video/mp4", 2))])
        assert await bridge.handle_incoming(**args) == DeliveryStatus.SKIPPED
        bot.send_photo.assert_not_called()
        bot.send_photo.return_value = SimpleNamespace(id=10, chat=SimpleNamespace(id=11))
        bot.send_video.return_value = SimpleNamespace(id=12, chat=SimpleNamespace(id=11))
        assert await bridge.handle_incoming(**args, recipient_max_user_id=21) == DeliveryStatus.CONFIRMED
        assert [store.get(mid, 11).max_msg_id for mid in (10, 12)] == ["75", "75"]
        assert store.get(12, 12) is None
        assert DmStore(conn, 102).get(12, 11) is None
        reply = SimpleNamespace(id=15, from_user=SimpleNamespace(id=11), reply_to_message=SimpleNamespace(id=12),
                                document=None, video=None, audio=None, voice=None, photo=None, text="reply")
        pool.send_text.return_value = "76"
        assert await bridge._handle_bot_reply(None, reply) == DeliveryStatus.CONFIRMED
        pool.send_text.assert_awaited_once_with(21, 999, "reply", reply_to="75")
        users[0].max_user_id = 25
        assert await bridge._handle_bot_reply(None, reply) == DeliveryStatus.SKIPPED
        assert pool.send_text.await_count == 1
        users[0].max_user_id = 21
        bot.send_video.side_effect = TimeoutError()
        args["msg_id"] = "77"
        bot.send_photo.return_value = SimpleNamespace(id=16, chat=SimpleNamespace(id=11))
        for _ in range(2):
            assert await bridge.handle_incoming(**args, recipient_max_user_id=21) == DeliveryStatus.UNKNOWN
        assert bot.send_photo.await_count == bot.send_video.await_count == 2
        assert store.get(16, 11).max_msg_id == "77"
    finally:
        store.stop()
        conn.close()


async def test_legacy_dm_ids_are_preserved_without_guessing_the_bot():
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE dm_map (tg_owner_id,bot_msg_id,max_user_id,max_chat_id,
                    max_msg_id,sender_name,created_at, PRIMARY KEY(tg_owner_id,bot_msg_id))""")
    conn.execute("INSERT INTO dm_map VALUES(11,7,21,999,'71','test',?)", (time.time(),))
    conn.commit()
    store = DmStore(conn, 101)
    store.start()
    try:
        assert store.get(7, 11) is None
        assert conn.execute("SELECT bot_account, max_msg_id FROM dm_map").fetchone() == (0, "71")
    finally:
        store.stop()
        conn.close()


async def test_mismatched_max_login_drops_early_packets(users, monkeypatch):
    lst = listener(users)
    lst.client = None
    client = Mock()
    client.account_id = 999
    client.disconnect = AsyncMock()
    async def login():
        await client.set_raw_callback.call_args.args[0](packet(999))
    client.connect_and_login = login
    monkeypatch.setattr("src.max.listener.BridgeMaxClient", Mock(return_value=client))
    with pytest.raises(RuntimeError, match="ACCOUNT_MISMATCH"):
        await lst._connect()
    assert lst.client is None and lst._packet_queue.empty()
    client.disconnect.assert_awaited_once()


async def test_wrong_telegram_session_is_never_exposed_for_sending(users, monkeypatch):
    from src.telegram.client_pool import TelegramClientPool

    client = AsyncMock()
    client.get_me.return_value = SimpleNamespace(id=999)
    monkeypatch.setattr("src.telegram.client_pool.Client", Mock(return_value=client))
    pool = TelegramClientPool(AppConfig(1, "h", users, []))
    assert await pool.init([users[0]]) == []
    assert pool.get_client(11) is None
    client.stop.assert_awaited_once()


async def test_group_catalog_excludes_dialogs_and_membership_uses_exact_id():
    client = object.__new__(BridgeMaxClient)
    channel = SimpleNamespace(id=12, title=None)
    group = SimpleNamespace(id=7, title="Alpha", participants_count=3)
    client._inner = SimpleNamespace(chats=[group], channels=[channel], dialogs=[SimpleNamespace(id=19)],
                                    get_chats=AsyncMock(side_effect=[[channel], [group]]))
    assert client.available_groups() == [
        {"id": 7, "title": "Alpha", "type": "CHAT", "members": 3},
        {"id": 12, "title": "Channel 12", "type": "CHANNEL", "members": None},
    ]
    assert await client.group_title(7) is None
    assert await client.group_title(7) == "Alpha"
