"""Read-only checks on the actual bridge sessions. No synthetic chat events."""

import asyncio
import logging
import time
from functools import partial

from pyrogram.errors import FloodWait

from .bridge.routing import ConfigLookup
from .storage.health import HealthStore

log = logging.getLogger("bridge.health")
INTERVAL = 60
PROBE_TIMEOUT = 12
SEND_TIMEOUT = 10
TO_MAX = "Telegram → MAX"
TO_TG = "MAX → Telegram"
BOTH = f"{TO_MAX} и {TO_TG}"


async def _telegram(client, account, chat=None):
    if not client or not client.is_connected:
        return False
    if chat is None:
        return (await client.get_me()).id == account
    # Iterating is essential: constructing the generator sends no RPC.
    # An empty history is a successful reply. Do not inspect or forward content.
    async for _ in client.get_chat_history(chat, limit=1):
        pass
    return True


async def _max(pool, account, skipped):
    if skipped:
        return None
    client = pool.get_client(account)
    if not client or not client.is_connected:
        return False
    pong = await client.ping(timeout=5.0)
    return pong is True and client is pool.get_client(account) and client.is_connected


class HealthMonitor:
    def __init__(self, config, tg_pool, max_pool, admin_bot, conn, bot_client=None):
        self.tg = tg_pool
        self.max = max_pool
        self.bot = bot_client
        self.admin = admin_bot
        self.store = HealthStore(conn, set(config.admin_bot.admin_ids) if admin_bot else set())
        self.lookup = ConfigLookup(config)
        self.users = self.lookup.get_unique_users()
        self.cooldown = tg_pool.history_pauses
        self.status = "Проверки связи ещё не завершены."

    async def _check_telegram(self, client, account, chat=None):
        if self.cooldown.get(account, 0) > time.monotonic():
            return None
        try:
            return await _telegram(client, account, chat)
        except FloodWait as exc:
            self.cooldown[account] = max(self.cooldown.get(account, 0),
                                         time.monotonic() + exc.value)
            return False

    def _checks(self):
        config = self.lookup.config
        group_users = {e.user.telegram_user_id for e in config.bridges}
        valid_max = set(self.max.get_all_user_ids())
        for user in self.users:
            tg_id, max_id = user.telegram_user_id, user.max_user_id
            if tg_id not in group_users and not config.bot_bridge:
                continue
            client = self.tg.get_client(tg_id)
            chats = self.lookup.get_tg_chat_ids_for_user(tg_id)
            for chat in chats or [None]:
                key = f"{tg_id}/{chat}"
                yield ("Telegram", key, BOTH if chat is not None else TO_TG,
                       partial(self._check_telegram, client, tg_id, chat))

            # main does not start a MAX listener when Telegram initialization
            # failed. Don't blame MAX or declare a recovery without a probe.
            skipped = client is None and max_id in valid_max
            yield ("MAX", str(max_id), BOTH if chats or config.bot_bridge else TO_MAX,
                   partial(_max, self.max, max_id, skipped))

        if self.bot:
            account = self.bot.me.id
            yield ("Telegram", "bridge_bot", BOTH,
                   partial(self._check_telegram, self.bot, account))

    async def check(self):
        checks = list(self._checks())
        async def run_probe(probe):
            # Build the coroutine only once its task starts, so an immediate
            # shutdown cannot leave a pre-created, unawaited coroutine.
            return await asyncio.wait_for(probe(), PROBE_TIMEOUT)

        replies = await asyncio.gather(
            *(run_probe(probe) for *_, probe in checks),
            return_exceptions=True,
        )
        # An individual transport can cancel its pending request on reconnect.
        # Cancellation of the whole gather still propagates during shutdown.
        results = {"Telegram": {}, "MAX": {}}
        directions = {}
        for (side, key, direction, _), reply in zip(checks, replies, strict=True):
            results[side][key] = None if reply is None else reply is True
            directions[key] = direction

        now = int(time.time())
        lines = []
        for side, samples in results.items():
            self.store.observe(side, samples, directions, now)
            lines.append(f"{side} {sum(ok is True for ok in samples.values())}/{len(samples)}"
                         f" (пропущено {sum(ok is None for ok in samples.values())})")
        self.status = "Успешные проверки " + ", ".join(lines)
        log.info("%s", self.status)

    async def _deliver(self, uid, now):
        notice = self.store.due(uid, now)
        if not notice:
            return
        self.store.reserve(notice, now)
        try:
            confirmed = await asyncio.wait_for(
                self.admin.notify_one(uid, notice.text()), timeout=SEND_TIMEOUT)
        except Exception:
            confirmed = False
        if confirmed is True:
            self.store.confirm(notice)
            log.info("Health notice confirmed for %s", notice.side)
        else:
            log.warning("Health notice unconfirmed for %s, retry scheduled", notice.side)

    async def deliver(self):
        if self.admin and self.admin.ready:
            now = int(time.time())
            outcomes = await asyncio.gather(
                *(self._deliver(uid, now) for uid in self.store.admins), return_exceptions=True)
            if any(isinstance(result, BaseException) for result in outcomes):
                log.error("Health notice delivery interrupted")

    async def run(self):
        while True:
            try:
                await self.check()
                await self.deliver()
            except Exception:
                log.error("Health monitor round failed")
            await asyncio.sleep(INTERVAL)
