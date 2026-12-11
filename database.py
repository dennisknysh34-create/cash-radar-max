import json
import os
import sqlite3
import threading
import time
from typing import Any, Optional

from config import CATEGORIES, DEAL_TYPES, DEFAULT_USER_BANKS


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.RLock()
        db_dir = os.path.dirname(db_path)
        if db_dir:
            os.makedirs(db_dir, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    chat_id INTEGER,
                    name TEXT DEFAULT '',
                    is_approved INTEGER DEFAULT 0,
                    is_paused INTEGER DEFAULT 0,
                    deal_types TEXT NOT NULL,
                    banks TEXT NOT NULL,
                    categories TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS channels (
                    username TEXT PRIMARY KEY,
                    bank_key TEXT,
                    is_enabled INTEGER DEFAULT 1,
                    last_post_id INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS seen_posts (
                    channel TEXT NOT NULL,
                    post_id INTEGER NOT NULL,
                    seen_at INTEGER NOT NULL,
                    PRIMARY KEY (channel, post_id)
                );

                CREATE TABLE IF NOT EXISTS sent_deals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    bank_key TEXT NOT NULL,
                    deal_type TEXT NOT NULL,
                    category TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    post_url TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def seed_defaults(
        self,
        default_channels: list[tuple[str, Optional[str]]],
        admin_ids: set[int],
        allowed_users: set[int],
    ) -> None:
        with self._lock, self._connect() as conn:
            for username, bank_key in default_channels:
                uname = username.lstrip("@").strip()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO channels (username, bank_key, is_enabled, last_post_id)
                    VALUES (?, ?, 1, 0)
                    """,
                    (uname, bank_key),
                )

            now = int(time.time())
            default_types = json.dumps(list(DEAL_TYPES.keys()), ensure_ascii=False)
            default_banks = json.dumps(DEFAULT_USER_BANKS, ensure_ascii=False)
            default_cats = json.dumps(list(CATEGORIES.keys()), ensure_ascii=False)

            for uid in (admin_ids | allowed_users):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO users
                        (user_id, chat_id, name, is_approved, is_paused, deal_types, banks, categories, created_at)
                    VALUES (?, NULL, '', 1, 0, ?, ?, ?, ?)
                    """,
                    (uid, default_types, default_banks, default_cats, now),
                )
                conn.execute("UPDATE users SET is_approved = 1 WHERE user_id = ?", (uid,))

    # --- Пользователи ---

    def _row_to_user(self, row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        if not row:
            return None
        return {
            "user_id": row["user_id"],
            "chat_id": row["chat_id"],
            "name": row["name"] or "",
            "is_approved": bool(row["is_approved"]),
            "is_paused": bool(row["is_paused"]),
            "deal_types": json.loads(row["deal_types"]),
            "banks": json.loads(row["banks"]),
            "categories": json.loads(row["categories"]),
            "created_at": row["created_at"],
        }

    def get_user(self, user_id: int) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    def ensure_user(
        self,
        user_id: int,
        chat_id: Optional[int] = None,
        name: str = "",
        auto_approve: bool = False,
    ) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                now = int(time.time())
                conn.execute(
                    """
                    INSERT INTO users
                        (user_id, chat_id, name, is_approved, is_paused, deal_types, banks, categories, created_at)
                    VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        chat_id,
                        name or "",
                        1 if auto_approve else 0,
                        json.dumps(list(DEAL_TYPES.keys()), ensure_ascii=False),
                        json.dumps(DEFAULT_USER_BANKS, ensure_ascii=False),
                        json.dumps(list(CATEGORIES.keys()), ensure_ascii=False),
                        now,
                    ),
                )
            else:
                if chat_id is not None:
                    conn.execute("UPDATE users SET chat_id = ? WHERE user_id = ?", (chat_id, user_id))
                if name:
                    conn.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, user_id))
                if auto_approve and not row["is_approved"]:
                    conn.execute("UPDATE users SET is_approved = 1 WHERE user_id = ?", (user_id,))
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    def set_user_approved(self, user_id: int, approved: bool) -> dict[str, Any]:
        user = self.ensure_user(user_id, auto_approve=approved)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_approved = ? WHERE user_id = ?",
                (1 if approved else 0, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    def set_user_paused(self, user_id: int, paused: bool) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE users SET is_paused = ? WHERE user_id = ?",
                (1 if paused else 0, user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    def toggle_user_filter(self, user_id: int, field: str, key: str) -> dict[str, Any]:
        if field not in ("deal_types", "banks", "categories"):
            raise ValueError(f"Unknown filter field: {field}")
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            user = self._row_to_user(row)
            items = list(user[field])
            if key in items:
                items.remove(key)
            else:
                items.append(key)
            conn.execute(
                f"UPDATE users SET {field} = ? WHERE user_id = ?",
                (json.dumps(items, ensure_ascii=False), user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    def get_active_users(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE is_approved = 1 AND is_paused = 0"
            ).fetchall()
            return [self._row_to_user(r) for r in rows]

    def get_all_users(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY created_at ASC").fetchall()
            return [self._row_to_user(r) for r in rows]

    def get_active_bank_keys(self) -> set[str]:
        active = set()
        for user in self.get_active_users():
            active.update(user["banks"])
        return active

    # --- Каналы ---

    def get_channels(self, only_enabled: bool = False) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            query = "SELECT * FROM channels"
            if only_enabled:
                query += " WHERE is_enabled = 1"
            query += " ORDER BY bank_key IS NOT NULL, username ASC"
            rows = conn.execute(query).fetchall()
            return [dict(r) for r in rows]

    def add_channel(self, username: str, bank_key: Optional[str] = None) -> None:
        uname = username.lstrip("@").strip()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channels (username, bank_key, is_enabled, last_post_id)
                VALUES (?, ?, 1, 0)
                ON CONFLICT(username) DO UPDATE SET
                    bank_key = excluded.bank_key,
                    is_enabled = 1
                """,
                (uname, bank_key),
            )

    def remove_channel(self, username: str) -> bool:
        uname = username.lstrip("@").strip()
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM channels WHERE LOWER(username) = LOWER(?)", (uname,))
            return cur.rowcount > 0

    def update_channel_last_post(self, username: str, post_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE channels SET last_post_id = ? WHERE username = ?",
                (post_id, username),
            )

    # --- Просмотренные посты и антидубли ---

    def is_post_seen(self, channel: str, post_id: int) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM seen_posts WHERE channel = ? AND post_id = ?",
                (channel, post_id),
            ).fetchone()
            return row is not None

    def mark_post_seen(self, channel: str, post_id: int) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO seen_posts (channel, post_id, seen_at) VALUES (?, ?, ?)",
                (channel, post_id, int(time.time())),
            )

    def cleanup_old_records(self, seen_days: int = 7, deals_days: int = 14) -> None:
        now = int(time.time())
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM seen_posts WHERE seen_at < ?", (now - seen_days * 86400,))
            conn.execute("DELETE FROM sent_deals WHERE created_at < ?", (now - deals_days * 86400,))

    def get_recent_deals(self, hours: int = 12) -> list[dict[str, Any]]:
        since = int(time.time()) - hours * 3600
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sent_deals WHERE created_at >= ? ORDER BY created_at DESC",
                (since,),
            ).fetchall()
            return [dict(r) for r in rows]

    def save_sent_deal(
        self,
        title: str,
        bank_key: str,
        deal_type: str,
        category: str,
        channel: str,
        post_url: str,
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sent_deals (title, bank_key, deal_type, category, channel, post_url, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (title, bank_key, deal_type, category, channel, post_url, int(time.time())),
            )

    # --- Метрики и /status ---

    def inc_stat(self, key: str, amount: int = 1) -> None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (f"stat_{key}",)).fetchone()
            current = int(row["value"]) if row else 0
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (f"stat_{key}", str(current + amount)),
            )

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def get_stats_summary(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT key, value FROM meta").fetchall()
            meta = {r["key"]: r["value"] for r in rows}
            users_total = conn.execute("SELECT COUNT(*) FROM users WHERE is_approved = 1").fetchone()[0]
            users_active = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_approved = 1 AND is_paused = 0"
            ).fetchone()[0]
            channels_total = conn.execute("SELECT COUNT(*) FROM channels WHERE is_enabled = 1").fetchone()[0]
        return {
            "users_total": users_total,
            "users_active": users_active,
            "channels_total": channels_total,
            "posts_scanned": int(meta.get("stat_posts_scanned", "0")),
            "posts_prefiltered": int(meta.get("stat_posts_prefiltered", "0")),
            "posts_ai_checked": int(meta.get("stat_posts_ai_checked", "0")),
            "deals_found": int(meta.get("stat_deals_found", "0")),
            "last_scan_at": meta.get("last_scan_at", "ещё не запускался"),
            "last_scan_error": meta.get("last_scan_error", "нет"),
        }
