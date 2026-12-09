"""Exercise platform receipts, restart deduplication and account-local message IDs."""

import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from pymax.exceptions import Error as MaxError

from src.bridge.bridge import Bridge
from src.bridge.mirror_tracker import MirrorTracker
from src.bridge.state import BridgeState
from src.bridge.routing import ConfigLookup
from src.delivery import DeliveryFailed, DeliveryStatus, UnconfirmedDelivery
from src.max.listener import MaxListener
from src.max.client_pool import MaxClientPool
from src.storage.messages import MessageStore
from src.telegram.listener import TelegramListener
from src.telegram.sender import TelegramSender
from src.types import AppConfig, BridgeEntry, BridgeEvent, MediaInfo, UserMapping


def receipt(mid, chat=-42):
    return SimpleNamespace(id=mid, chat=SimpleNamespace(id=chat))


# Restart and fixture cleanup must use the same loop as the test.
@pytest_asyncio.fixture(loop_scope="function")
async def store(tmp_path):
    db = MessageStore(str(tmp_path / "bridge.db"))
    db.start()
    yield db
    db.stop()


@pytest.fixture
def group(store):
    user = UserMapping("first", 11, 21)
    other = UserMapping("other", 12, 22)
    entry = BridgeEntry("group", -42, -222, user)
    config = AppConfig(1, "h", [user, other], [entry, BridgeEntry("group", -42, -222, other)])
    tg = Mock()
    tg.get_client.return_value = AsyncMock()
    pool = MaxClientPool(config, store.journal)
    client = AsyncMock()
    client.is_connected = True
    pool.set_listener(21, SimpleNamespace(client=client))
    bridge = Bridge(ConfigLookup(config), store, tg, pool, MirrorTracker(), BridgeState(),
                    bot_client=AsyncMock(), bot_groups={-42}, bot_user_id=101)
    return bridge, entry, client


async def test_unknown_send_is_not_repeated_after_restart(group, store):
    bridge, entry, client = group
    client.send_message.side_effect = TimeoutError()
    event = BridgeEvent("tg-to-max", entry, "tester", "text", text="sample", source_msg_id=17)
    assert await bridge.handle_event(event) == DeliveryStatus.UNKNOWN
    assert not bridge.state.last_confirmation
    assert store.get_max_msg_id(-42, 17, -222, tg_account_id=11) is None
    store.stop()
    store.start()
    assert await bridge.handle_event(event) == DeliveryStatus.SKIPPED
    client.send_message.assert_awaited_once()

    # MAX may publish the actual notification even though the send timed out.
    cid = client.send_message.await_args.kwargs["cid"]
    on_event = AsyncMock()
    listener = MaxListener(bridge.lookup.config, bridge.lookup, bridge.mirrors, on_event,
                           entry.user, journal=store.journal)
    await listener._handle_message({"payload": {"chatId": -222, "message": {
        "id": 800, "sender": 21, "cid": cid, "text": "sample"}}})
    on_event.assert_not_awaited()
    assert not store.journal.is_max_submission(-222, 22, cid)



async def test_definite_failure_can_be_retried(group, store):
    bridge, entry, client = group
    event = BridgeEvent("tg-to-max", entry, "tester", "text", sender_user_id=12, source_msg_id=17)
    assert await bridge.handle_event(event) == DeliveryStatus.FAILED  # account 22 absent
    client.send_message.side_effect = [{"payload": {"error": "invalid"}},
                                       {"payload": {"messageId": 71, "chatId": -222}}]
    bridge.max_pool.set_listener(22, SimpleNamespace(client=client))
    assert await bridge.handle_event(event) == DeliveryStatus.FAILED
    assert await bridge.handle_event(event) == DeliveryStatus.CONFIRMED
    assert store.get_max_msg_id(-42, 17, -222, tg_account_id=11) == "71"
    assert store.max_sender(-42, -222, "71") == 22
    delete = BridgeEvent("tg-to-max", entry, "unknown", "delete", delete_source_msg_id=17)
    client.delete_message.return_value = True
    bridge.max_pool.remove_listener(21)
    assert await bridge.handle_event(delete) == DeliveryStatus.CONFIRMED
    client.delete_message.assert_awaited_once_with(-222, [71])


@pytest.mark.parametrize("response", [
    {}, {"payload": {}}, {"payload": {"messageId": 0}},
    {"payload": {"messageId": 71, "message": {"id": 72}}},
    {"payload": {"messageId": 71, "chatId": -999}},
    MaxError("no_message", "No message in reply", "Message Error"),
])
async def test_max_ambiguous_acknowledgement(group, response):
    bridge, entry, client = group
    if isinstance(response, Exception):
        client.send_message.side_effect = response
    else:
        client.send_message.return_value = response
    event = BridgeEvent("tg-to-max", entry, "tester", "text", text="hi", source_msg_id=1)
    assert await bridge.handle_event(event) == DeliveryStatus.UNKNOWN
    assert await bridge.handle_event(event) == DeliveryStatus.SKIPPED
    client.send_message.assert_awaited_once()


async def test_reverse_echo_order_and_scoped_mutations(group, store):
    bridge, entry, _ = group
    bridge.bot_client.send_message.side_effect = [receipt(1011), receipt(1012)]
    for mid in ("51", "52"):
        event = BridgeEvent("max-to-tg", entry, "guest", "text", source_msg_id=mid, text="same")
        assert await bridge.handle_event(event) == DeliveryStatus.CONFIRMED
    observer = TelegramListener(bridge.lookup.config, bridge.lookup, bridge.mirrors,
                                bridge.handle_event, None, entry.user, message_store=store)
    for i in (1, 0):
        msg = receipt(41 + i)
        msg.text = bridge.bot_client.send_message.await_args_list[i].args[1]
        msg.forward_date = None
        msg.from_user = SimpleNamespace(id=999)
        await observer._observe_alias(None, msg)
        assert store.get_max_msg_id(-42, msg.id, -222, tg_account_id=11) is None
        msg.from_user.id = 101
        await observer._observe_alias(None, msg)
        assert store.get_max_msg_id(-42, msg.id, -222, tg_account_id=11) == str(51 + i)
        assert store.get_max_msg_id(-42, msg.id, -222, tg_account_id=12) is None
    bridge.bot_client.delete_messages.return_value = 1
    event = BridgeEvent("max-to-tg", entry, "unknown", "delete", delete_source_msg_id="52")
    assert await bridge.handle_event(event) == DeliveryStatus.CONFIRMED
    bridge.bot_client.delete_messages.assert_awaited_once_with(-42, [1012])
    event.event_type, event.edit_source_msg_id, event.text = "edit", "51", "new"
    bridge.bot_client.edit_message_text.return_value = receipt(1011)
    assert await bridge.handle_event(event) == DeliveryStatus.CONFIRMED
    assert bridge.bot_client.edit_message_text.await_args.args[:2] == (-42, 1011)

    # One account-local ID can denote different originals for different accounts.
    store.store(-42, 41, -222, "93", tg_account_id=12, max_account_id=22)
    assert store.get_max_msg_id(-42, 41, -222, tg_account_id=11) == "51"
    assert store.get_max_msg_id(-42, 41, -222, tg_account_id=12) == "93"
    store.store(-42, 41, -222, "94", tg_account_id=12, max_account_id=22)
    assert store.get_max_msg_id(-42, 41, -222, tg_account_id=12) is None
    assert store.get_tg_msg_ids(-222, "93", -42, tg_account_id=12) == []


@pytest.mark.parametrize("kind", ["text", "photo", "video", "audio", "file", "album"])
async def test_telegram_validates_every_receipt(kind):
    client = AsyncMock()
    sender = TelegramSender(client, -42)
    item = MediaInfo(b"test", "item", "image/jpeg")
    if kind == "album":
        client.send_media_group.return_value = [receipt(7)]
        with pytest.raises(UnconfirmedDelivery):
            await sender.album([item, item], ["one", "two"], None, None)
    elif kind == "text":
        client.send_message.return_value = receipt(9, -99)
        with pytest.raises(UnconfirmedDelivery):
            await sender.text("test")
    else:
        method = getattr(client, "send_document" if kind == "file" else f"send_{kind}")
        method.return_value = receipt(0)
        with pytest.raises(UnconfirmedDelivery):
            await sender.media(kind, item, "caption")
        method.return_value = receipt(7)
        assert await sender.media(kind, item, "caption") == 7
    with pytest.raises(DeliveryFailed):
        TelegramSender(None, -42)


async def test_legacy_migration_preserves_unknown_scope(tmp_path):
    path = tmp_path / "existing.db"
    sg = -1000000000123
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE message_map(tg_chat_id, tg_msg_id, max_chat_id, max_msg_id,
                 is_primary, created_at, PRIMARY KEY(tg_chat_id,tg_msg_id,max_chat_id))""")
    conn.execute("CREATE INDEX idx_mm_reverse ON message_map(max_chat_id,max_msg_id,tg_chat_id)")
    conn.executemany("INSERT INTO message_map VALUES(?,?,?,?,1,?)",
                     [(chat, mid, -22, source, time.time()) for chat, mid, source in
                      [(-4, 9, "71"), (sg, 8, "74"), (sg, 4, "75"), (sg, 5, "75")]])
    conn.commit()
    conn.close()
    store = MessageStore(str(path))
    for _ in range(2):
        store.start()
        try:
            assert store.connection.execute("SELECT count(*) FROM message_map").fetchone()[0] == 4
            assert store.get_max_msg_id(-4, 9, -22, tg_account_id=11) is None
            assert store.telegram_owner(-4, -22, "71") is None
            assert store.get_tg_msg_id(-22, "74", sg, tg_account_id=11) == 8
            assert store.get_tg_msg_ids(-22, "75", sg, tg_account_id=11) == []
        finally:
            store.stop()


async def test_replies_use_the_observing_account_or_omit_an_unresolved_target(group, store):
    bridge, entry, client = group
    store.store(-42, 50, -222, "501", tg_account_id=11)
    store.store(-42, 50, -222, "502", tg_account_id=12)
    client.send_message.side_effect = [{"payload": {"messageId": 601}},
                                       {"payload": {"messageId": 602}}]
    for account, expected in [(12, 502), (13, None)]:
        event = BridgeEvent("tg-to-max", entry, "test", "text", text="reply", source_msg_id=51,
                            source_tg_account_id=account, reply_to_source_msg_id=50)
        assert await bridge.handle_event(event) == DeliveryStatus.CONFIRMED
        assert client.send_message.await_args.kwargs["reply_to"] == expected


async def test_confirmed_fallback_does_not_report_the_attachment_as_delivered(group, store):
    bridge, entry, client = group
    client.send_message.return_value = {"payload": {"messageId": 789}}
    event = BridgeEvent("tg-to-max", entry, "test", "photo", source_msg_id=7)
    assert await bridge.handle_event(event) == DeliveryStatus.PARTIAL
    assert store.journal.status("tg-to-max", -42, 11, 7, "create") == "partial"
    assert not bridge.state.last_confirmation
    assert await bridge.handle_event(event) == DeliveryStatus.SKIPPED


@pytest.mark.parametrize("kind", ["photo", "file", "album"])
async def test_max_media_acknowledgement_after_upload(kind, group, monkeypatch):
    bridge, _, client = group
    pool = bridge.max_pool
    monkeypatch.setattr("src.max.client_pool.get_upload_url", AsyncMock(return_value="local"))
    monkeypatch.setattr("src.max.client_pool.upload_photo_to_url", AsyncMock(return_value="token"))
    monkeypatch.setattr(pool, "_upload_file_with_fallback", AsyncMock(return_value={"fileId": 9}))
    client.invoke_method.side_effect = [
        {"payload": {"message": {"id": 73}, "chatId": -222}}, {"payload": {"message": {}}},
    ]
    async def send():
        if kind == "photo":
            return await pool.send_photo(21, -222, b"photo")
        if kind == "file":
            return await pool.send_file(21, -222, b"file", "test")
        return await pool.send_media_multi(21, -222, [MediaInfo(b"file", "test", "text/plain"),
                                                       MediaInfo(b"photo", "test.jpg", "image/jpeg")])
    assert await send() == "73"
    with pytest.raises(UnconfirmedDelivery):
        await send()
    assert client.invoke_method.await_count == 2
    for call in client.invoke_method.await_args_list:
        payload = call.kwargs["payload"]
        assert pool.journal.is_max_submission(-222, 21, payload["message"]["cid"])
