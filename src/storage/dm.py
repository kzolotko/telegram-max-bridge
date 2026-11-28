"""
Maps TG bot message IDs → MAX DM context for reply routing.

When a MAX DM arrives, the bridge sends it via TG bot to the user.
DmStore remembers which bot message corresponds to which MAX user/chat,
so that when the user replies to the bot message, the bridge can route
the reply back to the correct MAX DM.

Keys are (bot_account, tg_owner_id, bot_msg_id) — because multiple users share the
same bot, and message IDs in different private chats could theoretically
overlap.
"""

import sqlite3
import time
import asyncio
import logging
from dataclasses import dataclass

from ..delivery import UnconfirmedDelivery

log = logging.getLogger("bridge.dm_store")


@dataclass
class DmContext:
    max_user_id: int
    max_chat_id: int
    max_msg_id: str
    sender_name: str
    max_account_id: int | None = None


class DmStore:
    """SQLite-backed mapping: (bot_account, tg_owner_id, bot_msg_id) → DmContext with TTL cleanup."""

    TTL_SECONDS = 24 * 60 * 60   # 24 hours
    CLEANUP_INTERVAL = 10 * 60   # 10 minutes
    MAX_SIZE = 50_000

    def __init__(self, conn: sqlite3.Connection, bot_id: int):
        self.bot_id = bot_id
        self._conn = conn
        self._cleanup_task: asyncio.Task | None = None

    def start(self):
        self._conn.execute("BEGIN IMMEDIATE")
        with self._conn:
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(dm_map)")}
            migrate = bool(columns and "bot_account" not in columns)
            if migrate:
                self._conn.execute("ALTER TABLE dm_map RENAME TO legacy_dm_map")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS dm_map (
                    bot_account INTEGER NOT NULL, tg_owner_id INTEGER NOT NULL,
                    bot_msg_id INTEGER NOT NULL, max_user_id INTEGER NOT NULL,
                    max_chat_id INTEGER NOT NULL, max_msg_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL, created_at REAL NOT NULL, max_account_id INTEGER, ambiguous INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (bot_account,tg_owner_id,bot_msg_id)
                )
            """)
            if columns and not migrate and "max_account_id" not in columns:
                self._conn.execute("ALTER TABLE dm_map ADD COLUMN max_account_id INTEGER")
            if columns and not migrate and "ambiguous" not in columns:
                self._conn.execute("ALTER TABLE dm_map ADD COLUMN ambiguous INTEGER NOT NULL DEFAULT 0")
            if migrate:
                self._conn.execute("""
                    INSERT INTO dm_map(bot_account,tg_owner_id,bot_msg_id,max_user_id,max_chat_id,
                                       max_msg_id,sender_name,created_at)
                    SELECT 0,tg_owner_id,bot_msg_id,max_user_id,max_chat_id,max_msg_id,sender_name,
                           created_at FROM legacy_dm_map
                """)
                self._conn.execute("DROP TABLE legacy_dm_map")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_dm_created ON dm_map(created_at)")
        # Purge entries that expired while the process was down.
        cutoff = time.time() - self.TTL_SECONDS
        cur = self._conn.execute("DELETE FROM dm_map WHERE created_at < ?", (cutoff,))
        self._conn.commit()
        if cur.rowcount:
            log.info("Startup: purged %d expired DM mappings", cur.rowcount)
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    def stop(self):
        if self._cleanup_task:
            self._cleanup_task.cancel()

    def store(self, bot_msg_id: int, context: DmContext, tg_owner_id: int):
        """Store mapping from bot message ID to MAX DM context."""
        now = time.time()
        self._conn.execute(
            "INSERT INTO dm_map "
            "(bot_account, tg_owner_id, bot_msg_id, max_user_id, max_chat_id, max_msg_id, sender_name, created_at, max_account_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(bot_account,tg_owner_id,bot_msg_id) DO UPDATE SET ambiguous=1 "
            "WHERE max_user_id!=excluded.max_user_id OR max_chat_id!=excluded.max_chat_id "
            "OR max_msg_id!=excluded.max_msg_id OR max_account_id IS NOT excluded.max_account_id",
            (self.bot_id, tg_owner_id, bot_msg_id, context.max_user_id,
             context.max_chat_id, context.max_msg_id, context.sender_name, now, context.max_account_id),
        )
        self._conn.commit()
        if self.get(bot_msg_id, tg_owner_id) is None:
            raise UnconfirmedDelivery("Conflicting Telegram ID in DM context")
        self._evict_if_needed()

    def get(self, bot_msg_id: int, tg_owner_id: int) -> DmContext | None:
        row = self._conn.execute(
            "SELECT max_user_id, max_chat_id, max_msg_id, sender_name, max_account_id FROM dm_map "
            "WHERE tg_owner_id=? AND bot_msg_id=? AND bot_account=? AND ambiguous=0",
            (tg_owner_id, bot_msg_id, self.bot_id),
        ).fetchone()
        if row:
            return DmContext(
                max_user_id=row[0],
                max_chat_id=row[1],
                max_msg_id=row[2],
                sender_name=row[3], max_account_id=row[4],
            )
        return None

    def _evict_if_needed(self):
        count = self._conn.execute("SELECT COUNT(*) FROM dm_map").fetchone()[0]
        if count > self.MAX_SIZE:
            evict_count = self.MAX_SIZE // 10
            self._conn.execute("""
                DELETE FROM dm_map WHERE rowid IN (
                    SELECT rowid FROM dm_map ORDER BY created_at ASC LIMIT ?
                )
            """, (evict_count,))
            self._conn.commit()

    async def _cleanup_loop(self):
        while True:
            await asyncio.sleep(self.CLEANUP_INTERVAL)
            cutoff = time.time() - self.TTL_SECONDS
            cur = self._conn.execute("DELETE FROM dm_map WHERE created_at < ?", (cutoff,))
            self._conn.commit()
            if cur.rowcount:
                log.debug("Cleanup: removed %d expired DM mappings", cur.rowcount)
