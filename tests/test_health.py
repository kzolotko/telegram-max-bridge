"""No credentials, platform clients or real messages."""

import asyncio
import sqlite3
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest
from pyrogram.errors import FloodWait

from src import health
from src.admin_bot import AdminBot
from src.health import HealthMonitor
from src.main import _supervise
from src.types import AdminBotConfig, AppConfig, BotBridgeConfig, BridgeEntry, UserMapping


class Telegram:
    is_connected = True

    def __init__(self, uid):
        self.me = NS(id=uid)
        self.get_me = AsyncMock(return_value=self.me)
        self.reads = []
        self.errors = {}

    async def get_chat_history(self, chat, limit):
        assert limit == 1
        self.reads.append(chat)
        if chat in self.errors:
            raise self.errors[chat]
        if chat == -2:
            yield NS(text="private-content")


class Rig:
    def __init__(self, tmp_path):
        first, second = UserMapping("private-name", 1, 11), UserMapping("other", 2, 12)
        self.config = AppConfig(1, "fake", [first, second], [
            BridgeEntry("private-group", -1, -11, first),
            BridgeEntry("private-group", -1, -11, second),
            BridgeEntry("another", -2, -12, first),
        ], admin_bot=AdminBotConfig("fake", [91]), sessions_dir=str(tmp_path))
        self.path = tmp_path / "bridge.db"
        self.now = 1800000000
        self.tg = {i: Telegram(i) for i in (1, 2)}
        self.mx = {i: NS(is_connected=True, ping=AsyncMock(return_value=True)) for i in (11, 12)}
        self.tg_pool = NS(get_client=self.tg.get, history_pauses={})
        self.max_pool = NS(get_client=self.mx.get, get_all_user_ids=lambda: [11, 12])
        self.admin = AdminBot.__new__(AdminBot)
        self.admin.ready = True
        self.admin._send_after = 0.0
        self.admin.bot = NS(send_message=AsyncMock(side_effect=self.send))
        self.receipts = {}
        self.sent = []
        self.bot = None
        self.db = None
        self.restart()

    async def send(self, uid, text, **kwargs):
        self.sent.append((uid, text))
        response = self.receipts.get(uid, NS(id=1, chat=NS(id=uid)))
        if isinstance(response, Exception):
            raise response
        return response

    def restart(self):
        if self.db:
            self.db.close()
        self.db = sqlite3.connect(self.path)
        self.admin._admin_ids = set(self.config.admin_bot.admin_ids)
        self.monitor = HealthMonitor(self.config, self.tg_pool, self.max_pool,
                                     self.admin, self.db, self.bot)

    async def rounds(self, n=1):
        for _ in range(n):
            await self.monitor.check()
            await self.monitor.deliver()
            self.now += 60


@pytest.fixture
def rig(tmp_path, monkeypatch):
    rig = Rig(tmp_path)
    monkeypatch.setattr(health, "time", NS(time=lambda: rig.now, monotonic=lambda: rig.now))
    yield rig
    rig.db.close()


async def test_silence_empty_history_and_transient_failures(rig):
    await rig.rounds(5)
    assert rig.tg[1].reads == [-1, -2] * 5
    assert rig.tg[2].get_me.await_count == 5
    for client in rig.mx.values():
        assert client.ping.await_count == 5
    for _ in range(3):
        rig.tg[1].errors[-1] = TimeoutError()
        rig.mx[11].ping.return_value = False
        await rig.rounds(2)
        rig.tg[1].errors.clear()
        rig.mx[11].ping.return_value = True
        await rig.rounds()
    assert not rig.sent


@pytest.mark.parametrize("side", ["Telegram", "MAX"])
async def test_partial_outage_restart_and_no_duplicates(rig, side, caplog):
    caplog.set_level("INFO")
    if side == "Telegram":
        rig.tg[1].errors[-2] = RuntimeError("private-error")
    else:
        rig.mx[12].ping.side_effect = RuntimeError("private-error")
    await rig.rounds(2)
    assert not rig.sent
    rig.restart()
    await rig.rounds(5)
    rig.restart()
    await rig.rounds(2)
    assert len(rig.sent) == 1
    uid, text = rig.sent[0]
    assert uid == 91 and f"Сбой связи с {side}" in text and "Telegram → MAX" in text
    assert ("1 из 3" if side == "Telegram" else "1 из 2") in text
    assert "15.01.2027 08:00:00 UTC" in text
    rig.mx[12].ping.side_effect = None
    rig.tg[1].errors.clear()
    await rig.rounds(3)
    assert len(rig.sent) == 2
    assert f"Связь с {side} восстановлена" in rig.sent[1][1]
    assert "08:09:00 UTC" in rig.sent[1][1]
    assert "private-" not in str(rig.sent) + caplog.text + "".join(rig.db.iterdump())
    assert not rig.db.execute("SELECT * FROM health_notice").fetchall()


async def test_alternating_failures_and_one_side_incident(rig):
    for i in range(6):
        rig.mx[11].ping.return_value = bool(i % 2)
        rig.mx[12].ping.return_value = not i % 2
        await rig.rounds()
    assert not rig.sent
    rig.mx[11].is_connected = rig.mx[12].is_connected = False
    await rig.rounds(4)
    rig.mx[11].is_connected = True
    await rig.rounds(4)
    assert len(rig.sent) == 1
    rig.mx[12] = NS(is_connected=True, ping=AsyncMock(return_value=True))
    await rig.rounds()
    assert len(rig.sent) == 2


async def test_secondary_telegram_and_forwarding_bot_are_probed(rig):
    rig.tg[2].get_me.return_value = NS(id=123)
    await rig.rounds(3)
    assert "Пересылка: MAX → Telegram." in rig.sent[0][1]
    rig.tg[2].get_me.return_value = NS(id=2)
    await rig.rounds()
    rig.config.bot_bridge = BotBridgeConfig("fake")
    rig.bot = Telegram(88)
    rig.bot.get_me.side_effect = TimeoutError()
    rig.restart()
    await rig.rounds(4)
    assert len(rig.sent) == 3
    assert "Сбой связи с Telegram" in rig.sent[-1][1]


async def test_failed_init_and_missing_listener(rig):
    del rig.tg[1]
    del rig.mx[11]
    await rig.rounds(4)
    assert len(rig.sent) == 1 and "с Telegram" in rig.sent[0][1]
    assert "пропущено 1" in rig.monitor.status
    rig.tg[1] = Telegram(1)
    await rig.rounds(4)
    assert len(rig.sent) == 3 and "с MAX" in rig.sent[-1][1]


async def test_no_admin_no_notification(rig):
    rig.config.admin_bot = None
    monitor = HealthMonitor(rig.config, rig.tg_pool, rig.max_pool, None, rig.db)
    rig.mx[11].is_connected = False
    for _ in range(4):
        await monitor.check()
        await monitor.deliver()
    assert not rig.sent
    assert "MAX 1/2" in monitor.status


@pytest.mark.parametrize("bad", [None, False, NS(id=1), NS(id=True, chat=NS(id=91)),
                                 NS(id=1, chat=NS(id=92)), TimeoutError("private-error")])
async def test_only_valid_receipt_confirms_and_recovery_summarizes(rig, bad, caplog):
    rig.receipts[91] = bad
    rig.mx[11].is_connected = False
    await rig.rounds(4)
    assert len(rig.sent) == 2
    rig.restart()
    await rig.rounds()
    assert len(rig.sent) == 2  # second retry delayed by two minutes
    rig.mx[11].is_connected = True
    rig.admin.ready = False
    await rig.rounds(3)
    rig.restart()
    rig.admin.ready = True
    rig.receipts.clear()
    await rig.rounds(5)
    assert len(rig.sent) == 3
    assert "уже завершился" in rig.sent[-1][1]
    assert "08:00:00 UTC" in rig.sent[-1][1] and "08:05:00 UTC" in rig.sent[-1][1]
    assert "private-error" not in caplog.text


async def test_independent_receipts_and_failed_recovery(rig):
    rig.config.admin_bot.admin_ids = [91, 92, 92]
    rig.restart()
    assert not await rig.admin.notify_one(93, "forbidden")
    rig.receipts[92] = None
    rig.mx[11].ping.return_value = False
    await rig.rounds(6)
    assert [uid for uid, _ in rig.sent].count(91) == 1
    rig.receipts.clear()
    await rig.rounds(5)
    assert "Сбой связи" in rig.sent[-1][1]
    rig.receipts[91] = None
    rig.mx[11].ping.return_value = True
    await rig.rounds()
    rig.restart()
    rig.receipts.clear()
    await rig.rounds(5)
    assert [uid for uid, text in rig.sent if "восстановлена" in text].count(92) == 1
    assert [uid for uid, text in rig.sent if "восстановлена" in text].count(91) == 2


async def test_hung_probes_and_notification_have_deadlines(rig, monkeypatch):
    monkeypatch.setattr(health, "PROBE_TIMEOUT", 0.02)
    monkeypatch.setattr(health, "SEND_TIMEOUT", 0.02)

    async def stuck(*args, **kwargs):
        await asyncio.Event().wait()

    rig.mx[11].ping.side_effect = stuck
    rig.tg[2].get_me.side_effect = stuck
    rig.admin.bot.send_message.side_effect = stuck
    await asyncio.wait_for(rig.rounds(4), 2)
    assert rig.mx[12].ping.await_count == 4
    assert rig.db.execute("SELECT count(*) FROM health_notice WHERE announced=0").fetchone() == (2,)
    rig.admin.bot.send_message.side_effect = rig.send
    await rig.rounds(6)
    assert len(rig.sent) == 2


async def test_flood_wait_does_not_fake_recovery_or_repeat_requests(rig):
    rig.tg[2].get_me.side_effect = TimeoutError()
    await rig.rounds(3)
    rig.tg[2].get_me.side_effect = FloodWait(180)
    await rig.rounds(3)
    assert len(rig.sent) == 1 and rig.tg[2].get_me.await_count == 4
    rig.tg[2].get_me.side_effect = None
    await rig.rounds()
    assert len(rig.sent) == 2


async def test_bot_down_at_start_and_supervision_shutdown(rig, monkeypatch):
    monkeypatch.setattr(health, "INTERVAL", 0.005)
    stop = asyncio.Event()
    rig.admin.ready = False
    rig.admin.stop = AsyncMock()
    rig.admin.start = AsyncMock(side_effect=lambda **kwargs: None)
    rig.mx[12].is_connected = False
    task = asyncio.create_task(_supervise(rig.config, rig.tg_pool, rig.max_pool,
                                         NS(connection=rig.db), stop, rig.admin))
    try:
        async with asyncio.timeout(2):
            while not rig.monitor.store.due(91, rig.now):
                await asyncio.sleep(0.005)
            assert (rig.path.parent / ".healthcheck").exists()
            assert not rig.sent
            rig.admin.ready = True
            while not rig.sent:
                await asyncio.sleep(0.005)
    finally:
        stop.set()
        await task
    rig.admin.stop.assert_awaited_once()
    assert not (rig.path.parent / ".healthcheck").exists()
    assert len(rig.sent) == 1


async def test_admin_start_retries_once_without_registering_twice(rig, monkeypatch):
    from src import admin_bot

    wait = AsyncMock()
    monkeypatch.setattr(admin_bot, "asyncio", NS(wait_for=asyncio.wait_for, sleep=wait))
    rig.admin.ready = False
    rig.admin._register_handlers = Mock()
    rig.admin.bot.start = AsyncMock(side_effect=[TimeoutError(), True])
    rig.admin.bot.is_initialized = False
    rig.admin.bot.is_connected = True
    rig.admin.bot.disconnect = AsyncMock()
    await rig.admin.start()
    assert rig.admin.ready
    rig.admin._register_handlers.assert_called_once()
    rig.admin.bot.disconnect.assert_awaited_once()
    wait.assert_awaited_once_with(60)


async def test_access_change_never_redirects_past_incident(rig):
    rig.admin.ready = False
    rig.tg[1].is_connected = False
    await rig.rounds(4)
    rig.tg[1].is_connected = True
    await rig.rounds()
    rig.config.admin_bot.admin_ids = [92]
    rig.restart()
    rig.admin.ready = True
    await rig.rounds(3)
    assert not rig.sent


async def test_retry_rate_is_capped_and_survives_restart(rig):
    rig.receipts[91] = None
    rig.tg[1].is_connected = False
    await rig.rounds(3)
    for seconds in [60, 120, 240, 480, 900, 900]:
        rig.restart()
        rig.now += seconds - 61
        count = len(rig.sent)
        await rig.monitor.deliver()
        assert len(rig.sent) == count
        rig.now += 1
        await rig.rounds()
        assert len(rig.sent) == count + 1


async def test_cancelled_request_cannot_stop_checks(rig):
    rig.mx[12].ping.side_effect = asyncio.CancelledError()
    rig.admin.bot.send_message.side_effect = asyncio.CancelledError()
    await rig.rounds(3)
    rig.admin.bot.send_message.side_effect = rig.send
    await rig.rounds(2)
    assert len(rig.sent) == 1 and "с MAX" in rig.sent[0][1]
