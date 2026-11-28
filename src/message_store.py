import logging
import secrets
import sqlite3
import time
import asyncio
from pathlib import Path

from .delivery import DeliveryJournal

log = logging.getLogger("bridge.store")


class MessageStore:
    """SQLite-backed bidirectional message ID mapping with TTL."""

    TTL_SECONDS = 24 * 60 * 60  # 24 hours
    CLEANUP_INTERVAL = 10 * 60  # 10 minutes
    VACUUM_INTERVAL = 24 * 60 * 60  # 24 hours

    def __init__(self, db_path: str = "sessions/bridge.db"):
        self._db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._cleanup_task: asyncio.Task | None = None

    def start(self):
        Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._db_path, timeout=10)
        self._conn.execute("PRAGMA journal_mode=WAL")
        # SQLite DDL and the old rows move in one transaction. Account zero
        # means the old schema did not record which Telegram client saw the ID.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(message_map)")}
            migrate = bool(columns and "tg_account_id" not in columns)
            if migrate:
                self._conn.execute("ALTER TABLE message_map RENAME TO legacy_message_map")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS message_map (
                    tg_chat_id INTEGER NOT NULL, tg_account_id INTEGER NOT NULL,
                    tg_msg_id INTEGER NOT NULL, max_chat_id INTEGER NOT NULL,
                    max_msg_id TEXT NOT NULL, max_account_id INTEGER,
                    is_primary INTEGER NOT NULL, authoritative INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY(tg_chat_id,tg_account_id,tg_msg_id,max_chat_id,max_msg_id)
                )
            """)
            if migrate:
                self._conn.execute("""
                    INSERT INTO message_map
                    SELECT tg_chat_id,0,tg_msg_id,max_chat_id,max_msg_id,NULL,is_primary,0,created_at
                    FROM legacy_message_map
                """)
                self._conn.execute("DROP TABLE legacy_message_map")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mm_reverse ON message_map"
                               "(max_chat_id,max_msg_id,tg_chat_id)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_mm_created ON message_map(created_at)")
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS telegram_echo (
                    token TEXT PRIMARY KEY, chat INTEGER NOT NULL, sender INTEGER NOT NULL,
                    max_chat INTEGER NOT NULL, max_id TEXT NOT NULL, first_item INTEGER NOT NULL,
                    created_at REAL NOT NULL
                )
            """)
            self._conn.commit()
        except BaseException:
            self._conn.rollback()
            self._conn.close()
            raise
        self.journal = DeliveryJournal(self._conn)
        # Purge entries that expired while the process was down.
        cutoff = time.time() - self.TTL_SECONDS
        self.journal.purge(cutoff)
        self._conn.execute("DELETE FROM telegram_echo WHERE created_at < ?", (cutoff,))
        cur = self._conn.execute("DELETE FROM message_map WHERE created_at < ?", (cutoff,))
        self._conn.commit()
        if cur.rowcount:
            log.info("Startup: purged %d expired message mappings", cur.rowcount)
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

    @property
    def connection(self) -> sqlite3.Connection:
        """Shared DB connection for other stores using the same database."""
        return self._conn

    def stop(self):
        if self._cleanup_task:
            self._cleanup_task.cancel()
        if self._conn:
            self._conn.close()
            self._conn = None

    def store(self, tg_chat_id: int, tg_msg_id: int, max_chat_id: int, max_msg_id: str,
              tg_msg_ids: list[int] | None = None, *, tg_account_id: int,
              max_account_id: int | None = None):
        rows = [(tg_chat_id, tg_account_id, mid, max_chat_id, str(max_msg_id), max_account_id,
                 int(mid == tg_msg_id), 1, time.time()) for mid in (tg_msg_ids or [tg_msg_id])]
        with self._conn:
            self._conn.executemany("""
                INSERT INTO message_map VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(tg_chat_id,tg_account_id,tg_msg_id,max_chat_id,max_msg_id)
                DO UPDATE SET authoritative=1, max_account_id=excluded.max_account_id,
                              is_primary=excluded.is_primary
            """, rows)

    def new_echo(self, chat_id: int, sender_id: int, max_chat_id: int, max_msg_id: str,
                 first_item: bool) -> str:
        token = secrets.token_hex(8)
        with self._conn:
            self._conn.execute("INSERT INTO telegram_echo VALUES (?,?,?,?,?,?,?)",
                               (token, chat_id, sender_id, max_chat_id, str(max_msg_id),
                                first_item, time.time()))
        return token

    def observe_echo(self, token: str, chat_id: int, sender_id: int, observer_id: int, msg_id: int):
        # The sender and chat are checked even if someone copies the invisible marker.
        with self._conn:
            self._conn.execute("""
                INSERT OR IGNORE INTO message_map
                SELECT chat, ?, ?, max_chat, max_id, NULL, first_item, 0, ?
                FROM telegram_echo WHERE token=? AND chat=? AND sender=?
            """, (observer_id, msg_id, time.time(), token, chat_id, sender_id))

    @staticmethod
    def _scope(chat_id: int, tg_account_id: int):
        # Channels and supergroups share message IDs across Telegram accounts.
        # Basic groups have account-local IDs, including bot/user perspectives.
        return (tg_account_id, chat_id <= -1000000000000)

    def _unique(self, sql, args):
        rows = self._conn.execute(sql, args).fetchmany(2)
        return rows[0][0] if len(rows) == 1 else None

    def get_max_msg_id(self, tg_chat_id, tg_msg_id, max_chat_id, *, tg_account_id):
        return self._unique("""
            SELECT DISTINCT max_msg_id FROM message_map
            WHERE tg_chat_id=? AND tg_msg_id=? AND max_chat_id=? AND (tg_account_id=? OR ?)
        """, (tg_chat_id, tg_msg_id, max_chat_id, *self._scope(tg_chat_id, tg_account_id)))

    def get_tg_msg_id(self, max_chat_id, max_msg_id, tg_chat_id, *, tg_account_id):
        mid = self._unique("""
            SELECT DISTINCT tg_msg_id FROM message_map WHERE max_chat_id=? AND max_msg_id=?
            AND tg_chat_id=? AND (tg_account_id=? OR ?) AND is_primary=1
        """, (max_chat_id, str(max_msg_id), tg_chat_id, *self._scope(tg_chat_id, tg_account_id)))

        if mid is not None and self.get_max_msg_id(tg_chat_id, mid, max_chat_id, tg_account_id=tg_account_id) == str(max_msg_id):
            return mid
        return None

    def get_tg_msg_ids(self, max_chat_id, max_msg_id, tg_chat_id, *, tg_account_id):
        if self.get_tg_msg_id(max_chat_id, max_msg_id, tg_chat_id, tg_account_id=tg_account_id) is None:
            return []
        rows = self._conn.execute("""
            SELECT DISTINCT tg_msg_id FROM message_map WHERE max_chat_id=? AND max_msg_id=?
            AND tg_chat_id=? AND (tg_account_id=? OR ?) ORDER BY tg_msg_id
        """, (max_chat_id, str(max_msg_id), tg_chat_id, *self._scope(tg_chat_id, tg_account_id)))
        ids = [row[0] for row in rows]
        if any(self.get_max_msg_id(tg_chat_id, mid, max_chat_id, tg_account_id=tg_account_id)
               != str(max_msg_id) for mid in ids):
            return []
        return ids

    def telegram_owner(self, tg_chat_id, max_chat_id, max_msg_id):
        return self._unique("""
            SELECT DISTINCT tg_account_id FROM message_map WHERE tg_chat_id=? AND max_chat_id=?
            AND max_msg_id=? AND authoritative=1
        """, (tg_chat_id, max_chat_id, str(max_msg_id)))

    def max_sender(self, tg_chat_id, max_chat_id, max_msg_id):
        return self._unique("""
            SELECT DISTINCT max_account_id FROM message_map WHERE tg_chat_id=? AND max_chat_id=?
            AND max_msg_id=? AND max_account_id IS NOT NULL
        """, (tg_chat_id, max_chat_id, str(max_msg_id)))

    async def _cleanup_loop(self):
        last_vacuum = time.time()
        while True:
            await asyncio.sleep(self.CLEANUP_INTERVAL)
            cutoff = time.time() - self.TTL_SECONDS
            self.journal.purge(cutoff)
            self._conn.execute("DELETE FROM telegram_echo WHERE created_at < ?", (cutoff,))
            cur = self._conn.execute(
                "DELETE FROM message_map WHERE created_at < ?", (cutoff,)
            )
            self._conn.commit()
            if cur.rowcount:
                log.debug("Cleanup: removed %d expired message mappings", cur.rowcount)
            # Periodic VACUUM to reclaim disk space
            if time.time() - last_vacuum > self.VACUUM_INTERVAL:
                self._conn.execute("VACUUM")
                last_vacuum = time.time()
                log.info("Database vacuumed")
