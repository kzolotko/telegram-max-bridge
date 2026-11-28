"""Delivery contracts for both platform adapters."""

from contextlib import contextmanager
from enum import Enum
import time
import secrets


class DeliveryStatus(Enum):
    CONFIRMED = "confirmed"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNKNOWN = "unknown"


class PartialDelivery(Exception):
    """A fallback or a subset of the original content was acknowledged."""


class DeliveryFailed(Exception):
    """The operation was rejected or could not be submitted."""


class UnconfirmedDelivery(Exception):
    """Submission may have succeeded. Never replay on this evidence alone."""


class MissingTarget(Exception):
    """There is no unambiguous mapping for the requested operation."""


class AlreadySubmitted(Exception):
    """An earlier attempt is confirmed, in flight, or lacks a definitive reply."""


class DeliveryJournal:
    """Commit the source key before issuing a network write.

    A process death leaves a pending row, which is as ambiguous as a timeout.
    The caller may retry a definite rejection, but never an uncertain send.
    """

    def __init__(self, connection):
        self.connection = connection
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS delivery_attempt (
                    direction TEXT NOT NULL, chat INTEGER NOT NULL, account INTEGER NOT NULL,
                    source TEXT NOT NULL, part TEXT NOT NULL, status TEXT NOT NULL,
                    created_at REAL NOT NULL, PRIMARY KEY(direction,chat,account,source,part)
                )
            """)
            connection.execute("CREATE INDEX IF NOT EXISTS idx_attempt_created ON delivery_attempt(created_at)")

            connection.execute("""
                CREATE TABLE IF NOT EXISTS max_submission (
                    chat INTEGER NOT NULL, sender INTEGER NOT NULL, cid INTEGER NOT NULL,
                    created_at REAL NOT NULL, PRIMARY KEY(chat,sender,cid)
                )
            """)

    def reserve_max_cid(self, chat: int, sender: int) -> int:
        # MAX echoes the client-generated cid even if its acknowledgement is lost.
        with self.connection:
            while True:
                cid = 1750000000000 + secrets.randbelow(250000000000)
                if self.connection.execute("INSERT OR IGNORE INTO max_submission VALUES (?,?,?,?)",
                                           (chat, sender, cid, time.time())).rowcount:
                    return cid

    def is_max_submission(self, chat, sender, cid):
        return self.connection.execute(
            "SELECT 1 FROM max_submission WHERE chat=? AND sender=? AND cid=?",
            (chat, sender, cid),
        ).fetchone() is not None

    @contextmanager
    def attempt(self, direction, chat, account, source, part):
        key = (direction, chat, account, str(source), part)
        with self.connection:
            cur = self.connection.execute("""
                INSERT INTO delivery_attempt VALUES (?,?,?,?,?,'pending',?)
                ON CONFLICT(direction,chat,account,source,part) DO UPDATE
                SET status='pending', created_at=excluded.created_at WHERE status='failed'
            """, (*key, time.time()))
        if not cur.rowcount:
            raise AlreadySubmitted()
        status = "unknown"
        try:
            yield
        except PartialDelivery:
            status = "partial"
            raise
        except DeliveryFailed:
            status = "failed"
            raise
        else:
            status = "confirmed"
        finally:
            with self.connection:
                self.connection.execute("""
                    UPDATE delivery_attempt SET status=?
                    WHERE direction=? AND chat=? AND account=? AND source=? AND part=?
                """, (status, *key))

    def status(self, direction, chat, account, source, part):
        row = self.connection.execute("""
            SELECT status FROM delivery_attempt WHERE direction=? AND chat=? AND account=?
            AND source=? AND part=?
        """, (direction, chat, account, str(source), part)).fetchone()
        return row[0] if row else None

    def purge(self, cutoff):
        self.connection.execute("DELETE FROM max_submission WHERE created_at < ?", (cutoff,))
        self.connection.execute("DELETE FROM delivery_attempt WHERE created_at < ?", (cutoff,))
