"""SQLite persistence for JET: messages, facts, reminders, action_log, and system_state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from core.config import DB_PATH


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def utc_today() -> str:
    """Return current UTC date string YYYY-MM-DD for API quota resets."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class MemoryStore:
    """Thread-safe SQLite store for JET state and history."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DB_PATH
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'chat',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    file_path TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    text TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    due_ts REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS action_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    args TEXT NOT NULL,
                    result TEXT NOT NULL,
                    success INTEGER NOT NULL DEFAULT 1,
                    source TEXT NOT NULL DEFAULT 'llm'
                );

                CREATE TABLE IF NOT EXISTS system_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS api_usage (
                    date_utc TEXT NOT NULL,
                    model TEXT NOT NULL,
                    requests INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (date_utc, model)
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @property
    def db_connection(self) -> sqlite3.Connection:
        """Shared SQLite connection for same-package stores (Brick 5 learning).

        Callers must hold :attr:`db_lock` around every use.
        """
        return self._conn

    @property
    def db_lock(self) -> threading.RLock:
        return self._lock

    # --- Messages ---
    def add_message(self, role: str, content: str, source: str = "chat") -> dict[str, Any]:
        ts = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages (role, content, source, created_at) VALUES (?, ?, ?, ?)",
                (role, content, source, ts),
            )
            self._conn.commit()
            return {
                "id": cur.lastrowid,
                "role": role,
                "content": content,
                "source": source,
                "created_at": ts,
            }

    def get_recent_messages(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, role, content, source, created_at FROM messages ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    # --- Facts / Notes ---
    def add_fact(
        self, title: str, content: str, file_path: str = "", tags: str = ""
    ) -> dict[str, Any]:
        ts = _now_iso()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO facts (title, content, file_path, tags, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (title, content, file_path, tags, ts, ts),
            )
            self._conn.commit()
            return {
                "id": cur.lastrowid,
                "title": title,
                "content": content,
                "file_path": file_path,
                "tags": tags,
                "created_at": ts,
                "updated_at": ts,
            }

    def list_facts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, title, content, file_path, tags, created_at, updated_at FROM facts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Reminders ---
    def add_reminder(self, minutes: float, text: str) -> dict[str, Any]:
        now = datetime.now()
        due_dt = now + timedelta(minutes=float(minutes))
        due_ts = time.time() + float(minutes) * 60.0
        created_at = now.isoformat(timespec="seconds")
        due_at = due_dt.isoformat(timespec="seconds")
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO reminders (text, due_at, due_ts, status, created_at)
                VALUES (?, ?, ?, 'pending', ?)
                """,
                (text, due_at, due_ts, created_at),
            )
            self._conn.commit()
            return {
                "id": cur.lastrowid,
                "text": text,
                "due_at": due_at,
                "due_ts": due_ts,
                "status": "pending",
                "created_at": created_at,
            }

    def get_pending_reminders(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, text, due_at, due_ts, status, created_at FROM reminders WHERE status = 'pending' ORDER BY due_ts ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_due_reminders(self, now_ts: float | None = None) -> list[dict[str, Any]]:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, text, due_at, due_ts, status, created_at FROM reminders WHERE status = 'pending' AND due_ts <= ? ORDER BY due_ts ASC",
                (ts,),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_reminder_triggered(self, reminder_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE reminders SET status = 'triggered' WHERE id = ? AND status = 'pending'",
                (reminder_id,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- Action Log ---
    def log_action(
        self,
        tool: str,
        args: Any,
        result: Any,
        success: bool = True,
        source: str = "llm",
    ) -> dict[str, Any]:
        ts = _now_iso()
        args_str = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
        result_str = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO action_log (timestamp, tool, args, result, success, source)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (ts, tool, args_str, result_str, 1 if success else 0, source),
            )
            self._conn.commit()
            return {
                "id": cur.lastrowid,
                "timestamp": ts,
                "tool": tool,
                "args": args_str,
                "result": result_str,
                "success": bool(success),
                "source": source,
            }

    def get_action_log(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, timestamp, tool, args, result, success, source FROM action_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- System State ---
    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM system_state WHERE key = ?",
                (key,),
            ).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        ts = _now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO system_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, str(value), ts),
            )
            self._conn.commit()

    # --- API Budget / Usage ---
    def increment_api_usage(
        self,
        model: str,
        requests: int = 1,
        tokens: int = 0,
        date_utc: str | None = None,
    ) -> dict[str, Any]:
        day = date_utc or utc_today()
        req_inc = max(0, int(requests))
        tok_inc = max(0, int(tokens))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO api_usage (date_utc, model, requests, tokens)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date_utc, model) DO UPDATE SET
                    requests = requests + excluded.requests,
                    tokens = tokens + excluded.tokens
                """,
                (day, model, req_inc, tok_inc),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT date_utc, model, requests, tokens FROM api_usage WHERE date_utc = ? AND model = ?",
                (day, model),
            ).fetchone()
        return dict(row) if row else {"date_utc": day, "model": model, "requests": req_inc, "tokens": tok_inc}

    def get_api_usage_for_date(self, date_utc: str | None = None) -> dict[str, dict[str, int]]:
        day = date_utc or utc_today()
        with self._lock:
            rows = self._conn.execute(
                "SELECT model, requests, tokens FROM api_usage WHERE date_utc = ?",
                (day,),
            ).fetchall()
        return {
            row["model"]: {"requests": int(row["requests"]), "tokens": int(row["tokens"])}
            for row in rows
        }
