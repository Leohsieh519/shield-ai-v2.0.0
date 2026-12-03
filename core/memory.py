"""Conversation memory backed by SQLite with auto-summarisation."""

import json
import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)


class Memory:
    """Per-user conversation history persisted to SQLite.

    Features:
    - Automatic summarisation when a conversation exceeds a threshold.
    - Long-term fact extraction (key user preferences / facts).
    """

    def __init__(
        self,
        db_path: str = "data/memory.db",
        max_messages: int = 50,
        summary_threshold: int = 20,
    ) -> None:
        self._max = max_messages
        self._summary_threshold = summary_threshold
        self._lock = threading.Lock()
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_db()
        self._summarise_callback = None

    def set_summarise_callback(self, cb):
        """Register an async callable ``cb(user_id, conversation_list) -> str``."""
        self._summarise_callback = cb

    # ── schema ──

    def _init_db(self) -> None:
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, timestamp);

                CREATE TABLE IF NOT EXISTS long_term (
                    user_id TEXT NOT NULL,
                    key_fact TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    timestamp TEXT NOT NULL,
                    PRIMARY KEY (user_id, key_fact)
                );

                CREATE TABLE IF NOT EXISTS summaries (
                    user_id TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    timestamp TEXT NOT NULL
                );
            """)
            self._conn.commit()

    # ── read / write ──

    def now(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def add_message(self, user_id: str, role: str, content: str, timestamp=None) -> None:
        ts = timestamp.isoformat() if timestamp else self.now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO conversations (user_id, role, content, timestamp) VALUES (?, ?, ?, ?)",
                (user_id, role, content, ts),
            )
            self._prune(user_id)
            self._conn.commit()

    def get_messages(self, user_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT role, content, timestamp FROM conversations WHERE user_id=? ORDER BY timestamp",
                (user_id,),
            ).fetchall()
        return [
            {"role": r, "content": c, "timestamp": t} for r, c, t in rows
        ]

    def truncate_before(self, user_id: str, count: int = 10) -> list[dict]:
        """Return the most recent *count* user-assistant pairs."""
        msgs = self.get_messages(user_id)
        return msgs[-(count * 2):] if count > 0 else msgs

    def _prune(self, user_id: str) -> None:
        """Keep at most *max_messages* rows per user."""
        self._conn.execute(
            """DELETE FROM conversations WHERE id IN (
                SELECT id FROM conversations WHERE user_id=?
                ORDER BY timestamp DESC LIMIT -1 OFFSET ?
            )""",
            (user_id, self._max),
        )

    def clear(self, user_id: str | None = None) -> None:
        with self._lock:
            if user_id:
                self._conn.execute("DELETE FROM conversations WHERE user_id=?", (user_id,))
                self._conn.execute("DELETE FROM summaries WHERE user_id=?", (user_id,))
                self._conn.execute("DELETE FROM long_term WHERE user_id=?", (user_id,))
            else:
                self._conn.execute("DELETE FROM conversations")
                self._conn.execute("DELETE FROM summaries")
                self._conn.execute("DELETE FROM long_term")
            self._conn.commit()

    # ── summarisation ──

    async def maybe_summarise(self, user_id: str) -> None:
        """If conversation is longer than threshold, summarise old messages."""
        msgs = self.get_messages(user_id)
        if len(msgs) <= self._summary_threshold or not self._summarise_callback:
            return

        # Keep the most recent threshold messages; summarise the rest
        keep = msgs[-self._summary_threshold:]
        to_summarise = msgs[:-self._summary_threshold]

        summary_text = await self._summarise_callback(user_id, to_summarise)

        with self._lock:
            # Remove summarised messages
            cut_ts = to_summarise[-1]["timestamp"]
            self._conn.execute(
                "DELETE FROM conversations WHERE user_id=? AND timestamp<=?",
                (user_id, cut_ts),
            )
            # Store summary
            self._conn.execute(
                "INSERT INTO summaries (user_id, summary, timestamp) VALUES (?, ?, ?)",
                (user_id, summary_text, self.now()),
            )
            self._conn.commit()

    def get_summary(self, user_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT summary FROM summaries WHERE user_id=? ORDER BY timestamp DESC LIMIT 1",
                (user_id,),
            ).fetchone()
        return row[0] if row else None

    # ── long-term memory ──

    def add_long_term(self, user_id: str, key_fact: str, category: str = "general") -> None:
        with self._lock:
            self._conn.execute(
                """INSERT OR REPLACE INTO long_term (user_id, key_fact, category, timestamp)
                   VALUES (?, ?, ?, ?)""",
                (user_id, key_fact, category, self.now()),
            )
            self._conn.commit()

    def get_long_term(self, user_id: str) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key_fact, category, timestamp FROM long_term WHERE user_id=? ORDER BY timestamp DESC",
                (user_id,),
            ).fetchall()
        return [{"fact": r[0], "category": r[1], "timestamp": r[2]} for r in rows]

    # ── stats ──

    def total_messages(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]

    def total_users(self) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(DISTINCT user_id) FROM conversations"
            ).fetchone()[0]
