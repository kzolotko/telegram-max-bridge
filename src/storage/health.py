"""Persistent probe streaks and one acknowledgement per incident and admin."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

THRESHOLD = 3
RETRY_SECONDS = (60, 120, 240, 480, 900)


@dataclass(frozen=True)
class Notice:
    id: int
    admin: int
    side: str
    direction: str
    failed: int
    total: int
    started: int
    ended: int | None
    announced: bool
    attempts: int

    def text(self) -> str:
        def stamp(ts):
            return datetime.fromtimestamp(ts, timezone.utc).strftime("%d.%m.%Y %H:%M:%S UTC")

        if self.ended is None:
            title = f"⚠️ Сбой связи с {self.side}"
            detail = "Проверьте /status."
            if self.side == "MAX":
                detail += " Если вход отклонён, используйте /authmax и /restart."
        else:
            title = (f"✅ Связь с {self.side} восстановлена" if self.announced
                     else f"ℹ️ Сбой связи с {self.side} уже завершился")
            detail = f"Проверки снова успешны с {stamp(self.ended)}."
        return (f"{title}\nПересылка: {self.direction}.\n"
                f"Проверок с ошибкой при обнаружении сбоя: {self.failed} из {self.total}.\n"
                f"Первая ошибка: {stamp(self.started)}.\n{detail}")


class HealthStore:
    def __init__(self, conn: sqlite3.Connection, admins: set[int]):
        self.db = conn
        self.admins = admins
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS health_streak (
                    side TEXT, target TEXT, started INTEGER, failures INTEGER,
                    PRIMARY KEY (side, target)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS health_notice (
                    id INTEGER PRIMARY KEY, admin INTEGER NOT NULL, side TEXT NOT NULL,
                    direction TEXT NOT NULL, failed INTEGER NOT NULL, total INTEGER NOT NULL,
                    started INTEGER NOT NULL, ended INTEGER,
                    announced INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0,
                    next_try INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS health_open ON health_notice(admin, side)
                WHERE ended IS NULL
            """)
            # Never retarget old notices after an access change.
            for (uid,) in conn.execute("SELECT DISTINCT admin FROM health_notice").fetchall():
                if uid not in admins:
                    conn.execute("DELETE FROM health_notice WHERE admin=?", (uid,))

    def observe(self, side: str, results: dict[str, bool | None],
                directions: dict[str, str], now: int):
        """None means untested. Only a fully successful round closes an incident."""
        with self.db:
            previous = {key: (start, count) for key, start, count in self.db.execute(
                "SELECT target, started, failures FROM health_streak WHERE side=?", (side,))}
            for key in previous:
                if key not in results or results[key] is True:
                    self.db.execute("DELETE FROM health_streak WHERE side=? AND target=?", (side, key))

            failed = []
            for key, ok in results.items():
                if ok is not False:
                    continue
                start, count = previous.get(key, (now, 0))
                if count < THRESHOLD:
                    count += 1
                    self.db.execute("INSERT OR REPLACE INTO health_streak VALUES (?,?,?,?)",
                                    (side, key, start, count))
                if count >= THRESHOLD:
                    failed.append((start, directions[key]))

            if failed:
                start = min(t for t, _ in failed)
                directions_at_risk = {d for _, d in failed}
                direction = (next(iter(directions_at_risk)) if len(directions_at_risk) == 1
                             else "Telegram → MAX и MAX → Telegram")
                self.db.executemany("""
                    INSERT OR IGNORE INTO health_notice(admin, side, direction, failed, total, started)
                    VALUES (?,?,?,?,?,?)
                """, [(uid, side, direction, len(failed), len(results), start) for uid in self.admins])
            elif results and all(results.values()):
                self.db.execute("""
                    UPDATE health_notice SET ended=?, attempts=0, next_try=0
                    WHERE side=? AND ended IS NULL
                """, (now, side))

    def due(self, admin: int, now: int) -> Notice | None:
        # One attempt per recipient per round, even after a long outage.
        row = self.db.execute("""
            SELECT id, admin, side, direction, failed, total, started, ended, announced, attempts
            FROM health_notice WHERE admin=? AND next_try<=?
              AND (ended IS NOT NULL OR announced=0)
            ORDER BY ended IS NULL DESC, id LIMIT 1
        """, (admin, now)).fetchone()
        return Notice(*row) if row else None

    def reserve(self, notice: Notice, now: int):
        # Commit before network I/O so a restart cannot defeat the retry interval.
        delay = RETRY_SECONDS[min(notice.attempts, len(RETRY_SECONDS) - 1)]
        with self.db:
            self.db.execute("UPDATE health_notice SET attempts=attempts+1, next_try=? WHERE id=?",
                            (now + delay, notice.id))

    def confirm(self, notice: Notice):
        with self.db:
            if notice.ended is None:
                self.db.execute("UPDATE health_notice SET announced=1 WHERE id=?", (notice.id,))
            else:
                self.db.execute("DELETE FROM health_notice WHERE id=?", (notice.id,))
