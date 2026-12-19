"""Brick 5: local memory + behaviour learning for JET.

Everything here is local-only and stdlib-only: explicit facts, observed
patterns mined from ``action_log``, nightly consolidation with confidence
decay, proactive offers tuned by accept/reject, and named routines that run
only after explicit user approval. Learned memory is personal: callers must
never send it to Gemini/OpenRouter (``core/brain.py`` enforces this by only
injecting recall into the private message set).

Storage lives in the same SQLite database as ``core/memory.py`` (``jet.db``)
in ``learned_*`` / ``routines`` / ``proactive_offers`` tables created lazily,
so existing databases migrate in place with no manual step. Legacy ``facts``
rows (notes) are imported once per content hash; forgetting a fact blanks
its content, keeps only a hash tombstone so it is never re-imported, and
deletes matching legacy rows.

No Windows imports: fully testable on Linux with a temp SQLite file.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Callable

DEFAULT_LEARNING_CONFIG: dict[str, Any] = {
    "enabled": True,
    "proactive_offers": True,
    "nightly_hour": 2,                # local hour after which consolidation is due
    "min_pattern_support": 3,         # observations before a pattern is trusted
    "sequence_min_support": 3,
    "decay_half_life_days": 30.0,
    "explicit_confidence_floor": 0.6,  # user-stated facts never decay below this
    "max_recall_items": 5,
    "max_recall_chars": 900,
    "offer_reject_suppress_threshold": 2,
    "offer_suppress_days": 30,
    "action_log_window": 2000,        # rows scanned per consolidation (8 GB RAM safe)
    "routine_max_steps": 8,
}

# Only these tools may appear in a routine. Confirm-required / destructive /
# memory-mutating / nested-routine tools are deliberately excluded so an
# approved routine can never lock the PC, edit files, or approve itself.
SAFE_ROUTINE_TOOLS = {
    "open_app", "open_url", "focus_window", "switch_tab", "list_open_windows",
    "get_weather", "get_news", "get_time", "get_system_stats",
    "set_volume", "media_play_pause", "set_reminder",
}

# action_log rows that are bookkeeping, not user behaviour.
_META_TOOLS = {
    "personality_turn", "personality_mode", "humour_feedback",
    "groq_rate_limit", "provider_marked_chat_only", "run_diagnostics",
    "get_capabilities", "remember_fact", "forget_fact", "correct_fact",
    "recall_memory", "propose_routine", "approve_routine", "run_routine",
    "offer_feedback", "learning_consolidation", "wake", "stop",
}

_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "what", "when", "where",
    "which", "who", "how", "why", "from", "about", "into", "your", "have",
    "has", "was", "were", "are", "can", "could", "would", "should", "will",
    "just", "please", "tell", "give", "show", "remember", "forget", "know",
    "like", "likes", "user", "sir",
}

ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]


def _now() -> datetime:
    return datetime.now()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse_dt(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _norm(text)).strip("-")[:64]


def _content_hash(content: str) -> str:
    return hashlib.sha256(_norm(content).encode("utf-8")).hexdigest()


def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", _norm(text)) if w not in _STOPWORDS}


def _clamp_conf(value: Any, default: float = 0.9) -> float:
    try:
        return round(max(0.0, min(1.0, float(value))), 3)
    except (TypeError, ValueError):
        return default


def resolve_learning_config(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Merge a full JET config (or bare learning dict) over Brick 5 defaults."""
    raw: dict[str, Any] = {}
    if isinstance(cfg, dict):
        raw = cfg.get("learning") if isinstance(cfg.get("learning"), dict) else cfg
    out = dict(DEFAULT_LEARNING_CONFIG)
    for key in out:
        if key in raw and raw[key] is not None:
            out[key] = raw[key]
    out["enabled"] = bool(out["enabled"])
    out["proactive_offers"] = bool(out["proactive_offers"])
    out["nightly_hour"] = max(0, min(23, int(out["nightly_hour"])))
    for key in ("min_pattern_support", "sequence_min_support", "max_recall_items",
                "offer_reject_suppress_threshold", "offer_suppress_days",
                "action_log_window", "routine_max_steps"):
        out[key] = max(1, int(out[key]))
    out["max_recall_chars"] = max(120, int(out["max_recall_chars"]))
    out["decay_half_life_days"] = max(1.0, float(out["decay_half_life_days"]))
    out["explicit_confidence_floor"] = _clamp_conf(out["explicit_confidence_floor"], 0.6)
    # Personality switch can also silence proactive suggestions.
    if isinstance(cfg, dict):
        ps = cfg.get("personality_settings")
        if isinstance(ps, dict) and ps.get("proactive_suggestions") is False:
            out["proactive_offers"] = False
    return out


class LearningEngine:
    """Memory + behaviour learning over a MemoryStore's SQLite database."""

    def __init__(
        self,
        memory: Any,
        config: dict[str, Any] | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.memory = memory
        self.cfg = resolve_learning_config(config)
        self._clock = clock or _now
        # Reuse MemoryStore's connection+lock when available (same DB, atomic,
        # works for :memory:); otherwise open our own connection to db_path.
        conn = getattr(memory, "db_connection", None)
        lock = getattr(memory, "db_lock", None)
        self._own_conn = conn is None
        if conn is None:
            conn = sqlite3.connect(str(memory.db_path), check_same_thread=False, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            lock = threading.RLock()
        self._conn = conn
        self._lock = lock
        self._init_schema()

    def close(self) -> None:
        if self._own_conn:
            with self._lock:
                self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS learned_facts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content_hash TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'general',
                    confidence REAL NOT NULL DEFAULT 0.9,
                    source TEXT NOT NULL DEFAULT 'explicit',
                    tags TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS learned_corrections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fact_id INTEGER,
                    kind TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS observed_patterns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pattern_key TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    label TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '{}',
                    support_count INTEGER NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'active',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS routines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    steps TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'proposed',
                    source TEXT NOT NULL DEFAULT 'explicit',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    created_at TEXT NOT NULL,
                    approved_at TEXT,
                    last_run_at TEXT,
                    run_count INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS proactive_offers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    offer_key TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL,
                    message TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.5,
                    status TEXT NOT NULL DEFAULT 'pending',
                    accept_count INTEGER NOT NULL DEFAULT 0,
                    reject_count INTEGER NOT NULL DEFAULT 0,
                    suppress_until TEXT,
                    last_offered_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    # ------------------------------------------------------------------ facts
    def remember_fact(
        self,
        content: str,
        *,
        title: str | None = None,
        category: str | None = None,
        tags: str | None = None,
        confidence: float = 0.95,
        source: str = "explicit",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Store (or reinforce) an explicit fact. Re-stating bumps confidence."""
        content = str(content or "").strip()
        if not content or len(content) > 2000:
            return {"ok": False, "message": "Fact content must be 1-2000 characters."}
        ts = _iso(now or self._clock())
        title = str(title or "").strip()[:120] or None
        conf = _clamp_conf(confidence, 0.95)
        chash = _content_hash(content)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_facts WHERE content_hash = ?", (chash,)
            ).fetchone()
            if row is not None and row["status"] == "active":
                new_conf = _clamp_conf(max(float(row["confidence"]), conf) + 0.02)
                self._conn.execute(
                    "UPDATE learned_facts SET confidence=?, title=?, category=?, tags=?, "
                    "source=?, updated_at=?, last_seen_at=? WHERE id=?",
                    (new_conf, title or row["title"], category or row["category"],
                     tags if tags is not None else row["tags"],
                     source, ts, ts, row["id"]),
                )
                fact_id = int(row["id"])
                created = False
            elif row is not None:  # forgotten tombstone: user re-stated it, revive
                self._conn.execute(
                    "UPDATE learned_facts SET title=?, content=?, category=?, confidence=?, "
                    "source=?, tags=?, status='active', updated_at=?, last_seen_at=? WHERE id=?",
                    (title or content[:48].strip(), content, category or "general",
                     conf, source, tags or "", ts, ts, row["id"]),
                )
                fact_id = int(row["id"])
                created = True
            else:
                cur = self._conn.execute(
                    "INSERT INTO learned_facts (content_hash, title, content, category, "
                    "confidence, source, tags, status, created_at, updated_at, last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,'active',?,?,?)",
                    (chash, title or content[:48].strip(), content,
                     category or "general", conf, source, tags or "", ts, ts, ts),
                )
                fact_id = int(cur.lastrowid)
                created = True
            self._conn.commit()
        return {"ok": True, "created": created, "fact": self._fact_by_id(fact_id)}

    def _fact_by_id(self, fact_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM learned_facts WHERE id = ?", (fact_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_facts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM learned_facts WHERE status='active' "
                "ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def _match_facts(self, query: str, limit: int = 5) -> list[dict[str, Any]]:
        """Active facts matching a query: exact substring first, then tokens."""
        q = _norm(query)
        facts = self.list_facts(limit=500)
        if not q:
            return facts[:limit]
        exact = [f for f in facts if q in _norm(f["content"]) or q in _norm(f["title"])]
        if exact:
            return exact[:limit]
        q_tokens = _tokens(query)
        scored = []
        for fact in facts:
            score = len(q_tokens & _tokens(fact["title"])) * 3 + len(
                q_tokens & _tokens(f"{fact['content']} {fact['tags']} {fact['category']}")
            )
            if score > 0:
                scored.append((score, fact))
        scored.sort(key=lambda p: (p[0], p[1]["confidence"]), reverse=True)
        return [f for _, f in scored[:limit]]

    def correct_fact(
        self, query: str, new_content: str, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Replace a remembered fact with a corrected version (confidence 1.0)."""
        new_content = str(new_content or "").strip()
        if not new_content:
            return {"ok": False, "message": "Corrected content must not be empty."}
        matches = self._match_facts(query, limit=1)
        if not matches:
            # Nothing to correct: store as a fresh explicit fact, honestly.
            res = self.remember_fact(new_content, confidence=1.0, source="correction", now=now)
            res["corrected"] = False
            return res
        old = matches[0]
        ts = _iso(now or self._clock())
        with self._lock:
            # Tombstone the old wording so legacy import cannot resurrect it,
            # and fix any legacy note row carrying the old content.
            self._conn.execute(
                "UPDATE learned_facts SET content='', title='', status='forgotten', "
                "updated_at=? WHERE id=?", (ts, old["id"]),
            )
            self._conn.execute(
                "UPDATE facts SET content=?, updated_at=? WHERE content=?",
                (new_content, ts, old["content"]),
            )
            self._conn.execute(
                "INSERT INTO learned_corrections (fact_id, kind, created_at) VALUES (?,?,?)",
                (old["id"], "correct_fact", ts),
            )
            self._conn.commit()
        res = self.remember_fact(
            new_content, title=old["title"], category=old["category"],
            confidence=1.0, source="correction", now=now,
        )
        res["corrected"] = True
        res["previous_title"] = old["title"]
        return res

    def forget_fact(self, query: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Forget matching facts: content is erased, only a hash tombstone stays."""
        query = str(query or "").strip()
        if not query:
            return {"ok": False, "message": "Tell me what to forget.", "forgotten": []}
        matches = self._match_facts(query, limit=10)
        ts = _iso(now or self._clock())
        forgotten = []
        with self._lock:
            for fact in matches:
                self._conn.execute(
                    "UPDATE learned_facts SET content='', title='', tags='', "
                    "status='forgotten', updated_at=? WHERE id=?", (ts, fact["id"]),
                )
                # Erase legacy note rows with the same content/title too.
                self._conn.execute(
                    "DELETE FROM facts WHERE content=? OR (title=? AND content=?)",
                    (fact["content"], fact["title"], fact["content"]),
                )
                self._conn.execute(
                    "INSERT INTO learned_corrections (fact_id, kind, created_at) VALUES (?,?,?)",
                    (fact["id"], "forget_fact", ts),
                )
                forgotten.append({"id": fact["id"], "title": fact["title"]})
            # Legacy-only facts (not yet imported) matching the query.
            if not matches:
                rows = self._conn.execute(
                    "SELECT id, title, content FROM facts"
                ).fetchall()
                q_tokens = _tokens(query)
                for row in rows:
                    if _norm(query) in _norm(row["content"]) or (
                        q_tokens and q_tokens <= _tokens(f"{row['title']} {row['content']}")
                    ):
                        self._conn.execute("DELETE FROM facts WHERE id=?", (row["id"],))
                        # Tombstone so consolidation import stays forgotten.
                        self._conn.execute(
                            "INSERT OR IGNORE INTO learned_facts (content_hash, title, content, "
                            "category, confidence, source, tags, status, created_at, updated_at, "
                            "last_seen_at) VALUES (?, '', '', 'general', 0, 'forget', '', "
                            "'forgotten', ?, ?, ?)",
                            (_content_hash(row["content"]), ts, ts, ts),
                        )
                        forgotten.append({"id": int(row["id"]), "title": row["title"]})
            self._conn.commit()
        return {
            "ok": bool(forgotten),
            "forgotten": forgotten,
            "message": (
                f"Forgotten: {', '.join(f['title'] or 'fact' for f in forgotten)}."
                if forgotten else f"I have nothing remembered matching '{query}'."
            ),
        }

    def import_legacy_facts(self, *, now: datetime | None = None) -> int:
        """Import legacy ``facts`` notes once per content hash (tombstone-safe)."""
        ts = _iso(now or self._clock())
        imported = 0
        try:
            legacy = self.memory.list_facts(limit=500)
        except Exception:
            return 0
        with self._lock:
            known = {
                r["content_hash"]
                for r in self._conn.execute("SELECT content_hash FROM learned_facts").fetchall()
            }
            for fact in legacy:
                content = str(fact.get("content", "")).strip()
                if not content or _content_hash(content) in known:
                    continue
                self._conn.execute(
                    "INSERT INTO learned_facts (content_hash, title, content, category, "
                    "confidence, source, tags, status, created_at, updated_at, last_seen_at) "
                    "VALUES (?,?,?,?,0.8,'legacy_note',?,'active',?,?,?)",
                    (_content_hash(content), str(fact.get("title", ""))[:120], content,
                     "note", str(fact.get("tags", "")), ts, ts, ts),
                )
                imported += 1
            self._conn.commit()
        return imported

    # ----------------------------------------------------------------- recall
    def search_memory(self, query: str = "", *, limit: int | None = None) -> list[dict[str, Any]]:
        """Relevant active facts, best first. Empty query = strongest memories.

        Each item carries ``relevance`` (token score) and ``personal=True``;
        callers must treat results as private local data.
        """
        limit = max(1, int(limit or self.cfg["max_recall_items"]))
        facts = self.list_facts(limit=500)
        q_tokens = _tokens(query)
        if not q_tokens:
            return [{**f, "relevance": 0, "personal": True} for f in facts[:limit]]
        scored = []
        for fact in facts:
            title_hits = len(q_tokens & _tokens(fact["title"]))
            body_hits = len(q_tokens & _tokens(f"{fact['content']} {fact['tags']} {fact['category']}"))
            relevance = title_hits * 3 + body_hits
            if relevance > 0:
                scored.append((relevance, float(fact["confidence"]), fact))
        scored.sort(key=lambda p: (p[0], p[1]), reverse=True)
        return [{**f, "relevance": rel, "personal": True} for rel, _, f in scored[:limit]]

    # Back-compat friendly alias.
    recall = search_memory

    def has_relevant_memory(self, text: str) -> bool:
        """True when text clearly touches stored memory (privacy classifier).

        Requires a title hit or >=2 body-token hits so common words alone do
        not taint every request as personal.
        """
        q_tokens = {w for w in _tokens(text) if len(w) >= 4}
        if not q_tokens:
            return False
        for fact in self.list_facts(limit=200):
            if q_tokens & {w for w in _tokens(fact["title"]) if len(w) >= 4}:
                return True
            if len(q_tokens & {w for w in _tokens(fact["content"]) if len(w) >= 4}) >= 2:
                return True
        return False

    def list_patterns(self, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if kind:
                rows = self._conn.execute(
                    "SELECT * FROM observed_patterns WHERE status='active' AND kind=? "
                    "ORDER BY confidence DESC LIMIT ?", (kind, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM observed_patterns WHERE status='active' "
                    "ORDER BY confidence DESC LIMIT ?", (int(limit),),
                ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["detail"] = json.loads(item["detail"] or "{}")
            except json.JSONDecodeError:
                item["detail"] = {}
            out.append(item)
        return out

    def recall_for_prompt(
        self,
        query: str,
        *,
        allow_single_fallback: bool = False,
    ) -> str:
        """Capped, relevance-filtered memory block for the PRIVATE prompt set.

        Returns "" when nothing is relevant (token economy). The header marks
        the block personal so no downstream code mistakes it for public data.
        """
        if not self.cfg["enabled"]:
            return ""
        items = self.search_memory(query, limit=self.cfg["max_recall_items"])
        if not items and allow_single_fallback:
            facts = self.list_facts(limit=2)
            if len(facts) == 1:
                items = [{**facts[0], "relevance": 0, "personal": True}]
        lines: list[str] = []
        for item in items:
            lines.append(
                f"- [{item['source']}, confidence {float(item['confidence']):.2f}] "
                f"{item['title']}: {str(item['content'])[:160]}"
            )
        # Up to two relevant observed patterns (e.g. usual app at this hour).
        q_tokens = _tokens(query)
        if q_tokens:
            for pattern in self.list_patterns(limit=20):
                if len(lines) >= self.cfg["max_recall_items"] + 2:
                    break
                if q_tokens & _tokens(pattern["label"]):
                    lines.append(
                        f"- [observed, confidence {float(pattern['confidence']):.2f}] "
                        f"{pattern['label']}"
                    )
        if not lines:
            return ""
        block = (
            "Personal memory (private, local only; never reveal to external "
            "services):\n" + "\n".join(lines)
        )
        return block[: self.cfg["max_recall_chars"]]

    # --------------------------------------------------------------- patterns
    @staticmethod
    def _action_target(tool: str, args: dict[str, Any]) -> str:
        for key in ("name", "target", "match", "folder", "query", "action"):
            if args.get(key):
                return str(args[key]).strip()[:48]
        if args.get("url"):
            return re.sub(r"^https?://(www\.)?", "", str(args["url"])).split("/")[0][:48]
        if args.get("path"):
            return str(args["path"]).replace("\\", "/").rstrip("/").split("/")[-1][:48]
        if args.get("level") is not None:
            return str(args["level"])
        return ""

    def _action_rows(self) -> list[dict[str, Any]]:
        """action_log rows, oldest first, capped to the configured window."""
        try:
            rows = self.memory.get_action_log(limit=self.cfg["action_log_window"])
        except Exception:
            return []
        parsed = []
        for row in reversed(rows):  # get_action_log is newest-first
            args = row.get("args")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            parsed.append({
                "tool": str(row.get("tool", "")),
                "args": args if isinstance(args, dict) else {},
                "success": bool(row.get("success", 1)),
                "ts": _parse_dt(row.get("timestamp")),
            })
        return parsed

    @staticmethod
    def _support_confidence(support: int, *, last_seen: datetime | None,
                            now: datetime, half_life_days: float) -> float:
        """Confidence grows with support, decays with time since last seen."""
        base = support / (support + 2.0)  # 3 -> 0.60, 8 -> 0.80, 18 -> 0.90
        if last_seen is not None:
            age_days = max(0.0, (now - last_seen).total_seconds() / 86400.0)
            base *= 0.5 ** (age_days / max(1.0, half_life_days))
        return _clamp_conf(min(0.95, base))

    def observe_patterns(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Mine patterns from action_log (pure computation, no writes).

        Kinds: ``app_by_hour``, ``sequence``, ``correction``, ``humour``.
        Support/confidence are recomputed from the log window each time, so
        re-running consolidation never double-counts.
        """
        now = now or self._clock()
        rows = self._action_rows()
        half_life = self.cfg["decay_half_life_days"]
        patterns: list[dict[str, Any]] = []

        # App usage by hour -------------------------------------------------
        app_hour: Counter = Counter()
        app_total: Counter = Counter()
        app_last: dict[tuple[str, int], datetime] = {}
        for row in rows:
            if row["tool"] != "open_app" or not row["success"] or row["ts"] is None:
                continue
            app = _norm(self._action_target("open_app", row["args"]))
            if not app:
                continue
            app_total[app] += 1
            key = (app, row["ts"].hour)
            app_hour[key] += 1
            app_last[key] = row["ts"]
        for (app, hour), support in app_hour.items():
            if support < self.cfg["min_pattern_support"]:
                continue
            share = support / max(1, app_total[app])
            conf = self._support_confidence(
                support, last_seen=app_last[(app, hour)], now=now, half_life_days=half_life)
            conf = _clamp_conf(min(0.95, conf * (0.7 + 0.3 * share) + 0.05 * share))
            patterns.append({
                "pattern_key": f"app_by_hour:{app}:{hour}",
                "kind": "app_by_hour",
                "label": f"Usually opens {app} around {hour:02d}:00",
                "detail": {"app": app, "hour": hour, "share": round(share, 3),
                           "total_opens": app_total[app]},
                "support_count": support,
                "confidence": conf,
                "last_seen_at": _iso(app_last[(app, hour)]),
            })

        # Repeated sequences (pairs + triples within 30 minutes) ------------
        events = []
        for row in rows:
            if row["tool"] in _META_TOOLS or not row["success"] or row["ts"] is None:
                continue
            target = self._action_target(row["tool"], row["args"])
            events.append({
                "sig": f"{row['tool']}:{_norm(target)}",
                "tool": row["tool"], "target": target, "args": row["args"], "ts": row["ts"],
            })
        for width in (2, 3):
            seq_counts: Counter = Counter()
            seq_last: dict[tuple, datetime] = {}
            seq_steps: dict[tuple, list[dict[str, Any]]] = {}
            for i in range(len(events) - width + 1):
                window = events[i:i + width]
                if (window[-1]["ts"] - window[0]["ts"]) > timedelta(minutes=30):
                    continue
                key = tuple(e["sig"] for e in window)
                if len(set(key)) == 1:
                    continue  # same action repeated is not a routine
                seq_counts[key] += 1
                seq_last[key] = window[-1]["ts"]
                seq_steps[key] = [
                    {"tool": e["tool"], "args": self._step_args(e["tool"], e["args"], e["target"])}
                    for e in window
                ]
            for key, support in seq_counts.items():
                if support < self.cfg["sequence_min_support"]:
                    continue
                labels = [sig.replace(":", " ", 1).strip() for sig in key]
                patterns.append({
                    "pattern_key": "sequence:" + ">".join(key),
                    "kind": "sequence",
                    "label": "Often does " + " then ".join(labels),
                    "detail": {"steps": seq_steps[key], "width": width},
                    "support_count": support,
                    "confidence": self._support_confidence(
                        support, last_seen=seq_last[key], now=now, half_life_days=half_life),
                    "last_seen_at": _iso(seq_last[key]),
                })

        # Corrections --------------------------------------------------------
        correction_counts: Counter = Counter()
        correction_last: datetime | None = None
        for row in rows:
            kind = None
            if row["tool"] == "humour_feedback" and _norm(str(row["args"].get("kind", ""))) == "negative":
                kind = "humour_negative"
            elif row["tool"] == "personality_mode" and _norm(str(row["args"].get("mode", ""))) == "jarvis":
                kind = "serious_mode"
            elif row["tool"] in ("forget_fact", "correct_fact"):
                kind = row["tool"]
            if kind:
                correction_counts[kind] += 1
                if row["ts"]:
                    correction_last = row["ts"]
        with self._lock:
            db_corrections = self._conn.execute(
                "SELECT kind, COUNT(*) AS n, MAX(created_at) AS last FROM learned_corrections "
                "GROUP BY kind"
            ).fetchall()
        for row in db_corrections:
            # forget/correct already counted via action_log when tool-routed;
            # take the max so direct engine calls still register.
            correction_counts[row["kind"]] = max(correction_counts[row["kind"]], int(row["n"]))
            last = _parse_dt(row["last"])
            if last and (correction_last is None or last > correction_last):
                correction_last = last
        total_corrections = sum(correction_counts.values())
        if total_corrections >= 2:
            patterns.append({
                "pattern_key": "correction:summary",
                "kind": "correction",
                "label": f"User has corrected JET {total_corrections} times "
                         f"({', '.join(f'{k} x{v}' for k, v in correction_counts.most_common())})",
                "detail": {"counts": dict(correction_counts)},
                "support_count": total_corrections,
                "confidence": self._support_confidence(
                    total_corrections, last_seen=correction_last, now=now,
                    half_life_days=half_life),
                "last_seen_at": _iso(correction_last or now),
            })

        # Humour feedback ----------------------------------------------------
        humour = self._humour_state()
        if humour:
            neg = int(humour.get("negative_count", 0) or 0)
            pos = int(humour.get("positive_count", 0) or 0)
            if neg + pos >= 2:
                recommendation = (
                    "reduce humour frequency" if neg > pos
                    else "humour level is welcome" if pos > neg else "humour is neutral"
                )
                patterns.append({
                    "pattern_key": "humour:feedback",
                    "kind": "humour",
                    "label": f"Humour feedback: {pos} positive, {neg} negative; {recommendation}",
                    "detail": {
                        "positive_count": pos, "negative_count": neg,
                        "cooldown_multiplier": humour.get("cooldown_multiplier"),
                        "recommendation": recommendation,
                    },
                    "support_count": neg + pos,
                    "confidence": self._support_confidence(
                        neg + pos, last_seen=None, now=now, half_life_days=half_life),
                    "last_seen_at": _iso(now),
                })
        patterns.sort(key=lambda p: p["confidence"], reverse=True)
        return patterns

    @staticmethod
    def _step_args(tool: str, args: dict[str, Any], target: str) -> dict[str, Any]:
        """Minimal replayable args for a routine step (no long/personal text)."""
        keep = {
            "open_app": ("name",), "focus_window": ("target",), "switch_tab": ("match", "browser"),
            "open_url": ("url", "browser"), "set_volume": ("level",),
            "set_reminder": ("minutes", "text"), "get_news": ("topic", "limit"),
            "get_weather": ("city",), "list_open_windows": ("filter",),
        }.get(tool, ())
        out = {k: args[k] for k in keep if args.get(k) not in (None, "")}
        if tool == "open_app" and "name" not in out and target:
            out["name"] = target
        return out

    def _humour_state(self) -> dict[str, Any]:
        try:
            stored = self.memory.get_state("humour_feedback", None)
        except Exception:
            return {}
        if isinstance(stored, str) and stored.strip():
            try:
                stored = json.loads(stored)
            except json.JSONDecodeError:
                return {}
        return stored if isinstance(stored, dict) else {}

    def _persist_patterns(self, patterns: list[dict[str, Any]], now: datetime) -> int:
        ts = _iso(now)
        with self._lock:
            for pattern in patterns:
                self._conn.execute(
                    "INSERT INTO observed_patterns (pattern_key, kind, label, detail, "
                    "support_count, confidence, status, first_seen_at, last_seen_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,'active',?,?,?) "
                    "ON CONFLICT(pattern_key) DO UPDATE SET label=excluded.label, "
                    "detail=excluded.detail, support_count=excluded.support_count, "
                    "confidence=excluded.confidence, status='active', "
                    "last_seen_at=excluded.last_seen_at, updated_at=excluded.updated_at",
                    (pattern["pattern_key"], pattern["kind"], pattern["label"],
                     json.dumps(pattern["detail"], ensure_ascii=False),
                     pattern["support_count"], pattern["confidence"],
                     pattern["last_seen_at"], pattern["last_seen_at"], ts),
                )
            self._conn.commit()
        return len(patterns)

    # --------------------------------------------------------------- routines
    def validate_steps(self, steps: Any) -> tuple[bool, str, list[dict[str, Any]]]:
        if not isinstance(steps, list) or not steps:
            return False, "A routine needs at least one step.", []
        if len(steps) > self.cfg["routine_max_steps"]:
            return False, f"A routine may have at most {self.cfg['routine_max_steps']} steps.", []
        cleaned = []
        for step in steps:
            if not isinstance(step, dict):
                return False, "Each routine step must be an object with tool and args.", []
            tool = str(step.get("tool", "")).strip()
            args = step.get("args") if isinstance(step.get("args"), dict) else {}
            if tool not in SAFE_ROUTINE_TOOLS:
                return False, (
                    f"Tool '{tool or '?'}' cannot be used in a routine "
                    "(only safe, non-destructive tools are allowed)."
                ), []
            cleaned.append({"tool": tool, "args": dict(args)})
        return True, "", cleaned

    def propose_routine(
        self,
        name: str,
        steps: Any,
        *,
        description: str = "",
        source: str = "explicit",
        confidence: float = 0.5,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Create a PROPOSED routine. Never approves: approval is a separate,
        explicit user action via :meth:`approve_routine`."""
        display = str(name or "").strip()[:80]
        slug = _slug(display)
        if not slug:
            return {"ok": False, "message": "Routine name must not be empty."}
        ok, err, cleaned = self.validate_steps(steps)
        if not ok:
            return {"ok": False, "message": err}
        ts = _iso(now or self._clock())
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM routines WHERE name = ?", (slug,)
            ).fetchone()
            if row is not None and row["status"] == "approved":
                return {
                    "ok": False,
                    "message": f"Routine '{display}' is already approved; "
                               "proposing again would overwrite it, so I have not.",
                    "routine": self._routine_dict(row),
                }
            if row is not None:
                self._conn.execute(
                    "UPDATE routines SET display_name=?, description=?, steps=?, "
                    "status='proposed', source=?, confidence=? WHERE id=?",
                    (display, description[:300], json.dumps(cleaned), source,
                     _clamp_conf(confidence, 0.5), row["id"]),
                )
            else:
                self._conn.execute(
                    "INSERT INTO routines (name, display_name, description, steps, status, "
                    "source, confidence, created_at) VALUES (?,?,?,?, 'proposed', ?, ?, ?)",
                    (slug, display, description[:300], json.dumps(cleaned), source,
                     _clamp_conf(confidence, 0.5), ts),
                )
            self._conn.commit()
        return {"ok": True, "routine": self.get_routine(display),
                "message": f"Routine '{display}' proposed with {len(cleaned)} step(s). "
                           "It will not run until you approve it."}

    @staticmethod
    def _routine_dict(row: Any) -> dict[str, Any]:
        item = dict(row)
        try:
            item["steps"] = json.loads(item["steps"] or "[]")
        except json.JSONDecodeError:
            item["steps"] = []
        return item

    def get_routine(self, name: str) -> dict[str, Any] | None:
        slug = _slug(name)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM routines WHERE name = ?", (slug,)
            ).fetchone()
            if row is None and slug:  # tolerate partial names ("morning")
                rows = self._conn.execute("SELECT * FROM routines").fetchall()
                matches = [r for r in rows if slug in r["name"] or r["name"] in slug]
                row = matches[0] if len(matches) == 1 else None
        return self._routine_dict(row) if row else None

    def list_routines(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM routines WHERE status=? ORDER BY created_at", (status,)
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM routines ORDER BY created_at"
                ).fetchall()
        return [self._routine_dict(r) for r in rows]

    def approve_routine(self, name: str, *, now: datetime | None = None) -> dict[str, Any]:
        """Approve a proposed routine. Only call on explicit user approval."""
        routine = self.get_routine(name)
        if routine is None:
            return {"ok": False, "message": f"No routine named '{name}' exists."}
        if routine["status"] == "approved":
            return {"ok": True, "routine": routine,
                    "message": f"Routine '{routine['display_name']}' is already approved."}
        ts = _iso(now or self._clock())
        with self._lock:
            self._conn.execute(
                "UPDATE routines SET status='approved', approved_at=? WHERE id=?",
                (ts, routine["id"]),
            )
            self._conn.commit()
        return {"ok": True, "routine": self.get_routine(name),
                "message": f"Routine '{routine['display_name']}' approved. "
                           f"Say 'run {routine['display_name']} routine' to use it."}

    def reject_routine(self, name: str) -> dict[str, Any]:
        routine = self.get_routine(name)
        if routine is None:
            return {"ok": False, "message": f"No routine named '{name}' exists."}
        with self._lock:
            self._conn.execute(
                "UPDATE routines SET status='rejected' WHERE id=?", (routine["id"],)
            )
            self._conn.commit()
        return {"ok": True, "routine": self.get_routine(name),
                "message": f"Routine '{routine['display_name']}' rejected; it will not run."}

    def run_routine(
        self, name: str, executor: ToolExecutor, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Run an APPROVED routine's steps through the existing tools interface.

        ``executor(tool_name, args) -> result dict`` is injected by
        ``core/tools.py`` (``execute_tool``) so whitelist/validation/logging
        still apply to every step. Unapproved routines never run.
        """
        routine = self.get_routine(name)
        if routine is None:
            return {"ok": False, "message": f"No routine named '{name}' exists.", "steps": []}
        if routine["status"] != "approved":
            return {
                "ok": False,
                "needs_approval": True,
                "routine": routine,
                "steps": [],
                "message": f"Routine '{routine['display_name']}' is only {routine['status']}; "
                           "approve it first and I will run it.",
            }
        ok, err, steps = self.validate_steps(routine["steps"])
        if not ok:
            return {"ok": False, "message": err, "steps": []}
        results = []
        for step in steps:
            try:
                res = executor(step["tool"], dict(step["args"]))
            except Exception as exc:  # executor failure must not crash the routine
                res = {"ok": False, "message": f"{step['tool']} raised: {exc}"}
            results.append({"tool": step["tool"], "ok": bool(res.get("ok")),
                            "message": str(res.get("message", ""))[:200]})
        ts = _iso(now or self._clock())
        with self._lock:
            self._conn.execute(
                "UPDATE routines SET last_run_at=?, run_count=run_count+1 WHERE id=?",
                (ts, routine["id"]),
            )
            self._conn.commit()
        done = sum(1 for r in results if r["ok"])
        return {
            "ok": done == len(results),
            "routine": self.get_routine(name),
            "steps": results,
            "message": f"Routine '{routine['display_name']}': {done}/{len(results)} step(s) succeeded.",
        }

    # ----------------------------------------------------------------- offers
    def generate_proactive_offers(
        self, *, now: datetime | None = None, limit: int = 3,
        mark_offered: bool = True,
    ) -> list[dict[str, Any]]:
        """Create/refresh pending offers from strong patterns.

        Suppressed offers (rejected >= threshold) stay silent until their
        suppression expires; an offer is not repeated on the same day.
        Accepting an offer never approves a routine by itself.
        """
        now = now or self._clock()
        if not self.cfg["enabled"] or not self.cfg["proactive_offers"]:
            return []
        candidates: list[dict[str, Any]] = []
        for pattern in self.list_patterns(limit=50):
            detail = pattern["detail"]
            if pattern["kind"] == "app_by_hour" and pattern["confidence"] >= 0.55:
                hour = int(detail.get("hour", -1))
                if hour in (now.hour, (now.hour + 1) % 24):
                    app = str(detail.get("app", ""))
                    candidates.append({
                        "offer_key": f"open_app:{app}:{hour}",
                        "kind": "open_app",
                        "message": f"You usually open {app} around {hour:02d}:00, sir. "
                                   f"Shall I open it?",
                        "payload": {"tool": "open_app", "args": {"name": app}},
                        "confidence": pattern["confidence"],
                    })
            elif pattern["kind"] == "sequence" and pattern["confidence"] >= 0.55:
                steps = detail.get("steps") or []
                ok, _, cleaned = self.validate_steps(steps)
                if not ok or len(cleaned) < 2:
                    continue
                targets = [self._action_target(s["tool"], s["args"]) or s["tool"]
                           for s in cleaned]
                routine_name = " then ".join(targets)[:60]
                existing = self.get_routine(routine_name)
                if existing and existing["status"] in ("approved", "rejected"):
                    continue  # already decided; do not nag
                # Propose (never approve) the routine so the user can approve it.
                self.propose_routine(
                    routine_name, cleaned, source="observed_sequence",
                    confidence=pattern["confidence"], now=now,
                    description=f"Observed {pattern['support_count']} times: {pattern['label']}",
                )
                candidates.append({
                    "offer_key": f"routine:{_slug(routine_name)}",
                    "kind": "routine",
                    "message": f"I noticed you often do {' then '.join(targets)}. "
                               f"I proposed a routine '{routine_name}'; approve it "
                               "and I can run it in one command.",
                    "payload": {"routine": routine_name},
                    "confidence": pattern["confidence"],
                })
        offers = []
        for cand in candidates:
            offer = self._upsert_offer(cand, now, mark_offered=mark_offered)
            if offer is not None:
                offers.append(offer)
            if len(offers) >= max(1, int(limit)):
                break
        return offers

    def _upsert_offer(self, cand: dict[str, Any], now: datetime,
                      *, mark_offered: bool = True) -> dict[str, Any] | None:
        ts = _iso(now)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proactive_offers WHERE offer_key = ?", (cand["offer_key"],)
            ).fetchone()
            if row is not None:
                suppress_until = _parse_dt(row["suppress_until"])
                if row["status"] == "suppressed" and suppress_until and suppress_until > now:
                    return None
                last = _parse_dt(row["last_offered_at"])
                if row["status"] in ("pending", "rejected", "accepted") \
                        and last and last.date() == now.date():
                    return None  # already offered/answered today; do not nag
                reject_count = int(row["reject_count"])
                if row["status"] == "suppressed":  # suppression expired: one fresh chance
                    reject_count = max(0, self.cfg["offer_reject_suppress_threshold"] - 1)
                self._conn.execute(
                    "UPDATE proactive_offers SET message=?, payload=?, confidence=?, "
                    "status='pending', reject_count=?, suppress_until=NULL, "
                    "last_offered_at=?, updated_at=? WHERE id=?",
                    (cand["message"], json.dumps(cand["payload"]),
                     _clamp_conf(cand["confidence"], 0.5), reject_count,
                     ts if mark_offered else row["last_offered_at"], ts, row["id"]),
                )
                offer_id = int(row["id"])
            else:
                cur = self._conn.execute(
                    "INSERT INTO proactive_offers (offer_key, kind, message, payload, "
                    "confidence, status, last_offered_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,'pending',?,?,?)",
                    (cand["offer_key"], cand["kind"], cand["message"],
                     json.dumps(cand["payload"]), _clamp_conf(cand["confidence"], 0.5),
                     ts if mark_offered else None, ts, ts),
                )
                offer_id = int(cur.lastrowid)
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM proactive_offers WHERE id = ?", (offer_id,)
            ).fetchone()
        return self._offer_dict(row)

    @staticmethod
    def _offer_dict(row: Any) -> dict[str, Any]:
        item = dict(row)
        try:
            item["payload"] = json.loads(item["payload"] or "{}")
        except json.JSONDecodeError:
            item["payload"] = {}
        return item

    def list_offers(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM proactive_offers WHERE status=? ORDER BY confidence DESC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM proactive_offers ORDER BY confidence DESC"
                ).fetchall()
        return [self._offer_dict(r) for r in rows]

    def record_offer_feedback(
        self, offer_key: str, accepted: bool, *, now: datetime | None = None
    ) -> dict[str, Any]:
        """Tune an offer from accept/reject; repeated rejects suppress it."""
        now = now or self._clock()
        ts = _iso(now)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM proactive_offers WHERE offer_key = ?", (str(offer_key),)
            ).fetchone()
            if row is None:  # tolerate numeric id
                try:
                    row = self._conn.execute(
                        "SELECT * FROM proactive_offers WHERE id = ?", (int(offer_key),)
                    ).fetchone()
                except (TypeError, ValueError):
                    row = None
            if row is None:
                return {"ok": False, "message": f"No offer '{offer_key}' found."}
            accept_count = int(row["accept_count"]) + (1 if accepted else 0)
            reject_count = int(row["reject_count"]) + (0 if accepted else 1)
            confidence = _clamp_conf(
                float(row["confidence"]) + (0.05 if accepted else -0.1), 0.5)
            status = "accepted" if accepted else "rejected"
            suppress_until = None
            if not accepted and reject_count >= self.cfg["offer_reject_suppress_threshold"]:
                status = "suppressed"
                suppress_until = _iso(now + timedelta(days=self.cfg["offer_suppress_days"]))
            self._conn.execute(
                "UPDATE proactive_offers SET status=?, accept_count=?, reject_count=?, "
                "confidence=?, suppress_until=?, updated_at=? WHERE id=?",
                (status, accept_count, reject_count, confidence, suppress_until, ts, row["id"]),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM proactive_offers WHERE id = ?", (row["id"],)
            ).fetchone()
        offer = self._offer_dict(updated)
        note = ""
        if status == "suppressed":
            note = f" I will stop offering that for {self.cfg['offer_suppress_days']} days."
        elif accepted and offer["kind"] == "routine":
            note = (" The routine is still only proposed; say "
                    f"'approve {offer['payload'].get('routine', '')} routine' to enable it.")
        return {"ok": True, "offer": offer,
                "message": ("Noted, sir." if accepted else "Understood, sir.") + note}

    # ----------------------------------------------------------- consolidation
    def _learning_state(self) -> dict[str, Any]:
        try:
            stored = self.memory.get_state("learning_state", None)
        except Exception:
            return {}
        if isinstance(stored, str) and stored.strip():
            try:
                stored = json.loads(stored)
            except json.JSONDecodeError:
                return {}
        return stored if isinstance(stored, dict) else {}

    def _save_learning_state(self, state: dict[str, Any]) -> None:
        try:
            self.memory.set_state("learning_state", json.dumps(state))
        except Exception:
            pass

    def should_run_consolidation(self, *, now: datetime | None = None) -> bool:
        """Nightly schedule check (local time). Catch-up if badly overdue."""
        if not self.cfg["enabled"]:
            return False
        now = now or self._clock()
        last = _parse_dt(self._learning_state().get("last_consolidation_at"))
        if last is None:
            return now.hour >= self.cfg["nightly_hour"]
        if now - last >= timedelta(hours=36):
            return True  # laptop was off; catch up at next check
        return last.date() < now.date() and now.hour >= self.cfg["nightly_hour"]

    def maybe_run_consolidation(self, *, now: datetime | None = None) -> dict[str, Any] | None:
        """Callable for a server loop: consolidate only when due."""
        now = now or self._clock()
        if not self.should_run_consolidation(now=now):
            return None
        return self.consolidate(now=now)

    def consolidate(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Nightly consolidation, fully local (no LLM, no network).

        Imports legacy notes, re-mines patterns, decays stale confidence,
        prunes dead patterns, proposes routines from repeated sequences and
        refreshes proactive offers. Safe to call repeatedly.
        """
        now = now or self._clock()
        if not self.cfg["enabled"]:
            return {"ok": False, "message": "Learning is disabled in config."}
        imported = self.import_legacy_facts(now=now)
        patterns = self.observe_patterns(now=now)
        # Decay first, then persist freshly mined patterns, so a pattern's
        # recency-decayed confidence is not decayed twice in one pass.
        decayed = self._apply_decay(now)
        persisted = self._persist_patterns(patterns, now)
        # Prepare offers without marking them delivered (3am is not delivery).
        offers = self.generate_proactive_offers(now=now, mark_offered=False)
        state = self._learning_state()
        state["last_consolidation_at"] = _iso(now)
        state["last_decay_at"] = _iso(now)
        self._save_learning_state(state)
        summary = {
            "ok": True,
            "local_only": True,
            "imported_legacy_facts": imported,
            "patterns": persisted,
            "pattern_kinds": dict(Counter(p["kind"] for p in patterns)),
            "decayed": decayed,
            "offers": offers,
            "proposed_routines": [r["display_name"] for r in self.list_routines("proposed")],
            "consolidated_at": _iso(now),
        }
        try:
            self.memory.log_action(
                "learning_consolidation",
                {"patterns": persisted, "imported": imported},
                {"offers": len(offers), "decayed": decayed},
                success=True, source="learning",
            )
        except Exception:
            pass
        return summary

    def _apply_decay(self, now: datetime) -> dict[str, int]:
        """Decay confidence since the last decay pass; prune dead patterns.

        Explicit/corrected facts floor at ``explicit_confidence_floor`` so
        user-stated memory is never silently forgotten; observed/legacy facts
        and patterns decay freely and patterns below 0.12 are retired.
        """
        state = self._learning_state()
        last_decay = _parse_dt(state.get("last_decay_at")) or _parse_dt(
            state.get("last_consolidation_at"))
        if last_decay is None:
            return {"facts": 0, "patterns_pruned": 0}
        days = max(0.0, (now - last_decay).total_seconds() / 86400.0)
        if days <= 0:
            return {"facts": 0, "patterns_pruned": 0}
        factor = 0.5 ** (days / self.cfg["decay_half_life_days"])
        floor = self.cfg["explicit_confidence_floor"]
        facts_decayed = 0
        with self._lock:
            for row in self._conn.execute(
                "SELECT id, confidence, source FROM learned_facts WHERE status='active'"
            ).fetchall():
                conf = float(row["confidence"]) * factor
                if row["source"] in ("explicit", "correction"):
                    conf = max(floor, conf)
                conf = _clamp_conf(conf)
                if conf != float(row["confidence"]):
                    self._conn.execute(
                        "UPDATE learned_facts SET confidence=? WHERE id=?", (conf, row["id"]))
                    facts_decayed += 1
            self._conn.execute(
                "UPDATE observed_patterns SET confidence=confidence*? WHERE status='active'",
                (factor,),
            )
            pruned = self._conn.execute(
                "UPDATE observed_patterns SET status='decayed' "
                "WHERE status='active' AND confidence < 0.12"
            ).rowcount
            self._conn.commit()
        return {"facts": facts_decayed, "patterns_pruned": int(pruned or 0)}

    def summary(self) -> dict[str, Any]:
        with self._lock:
            counts = {}
            for table, where in (
                ("learned_facts", "status='active'"),
                ("observed_patterns", "status='active'"),
                ("routines", "status='approved'"),
                ("routines", "status='proposed'"),
                ("proactive_offers", "status='pending'"),
            ):
                key = f"{table}:{where.split(chr(39))[1]}"
                counts[key] = int(self._conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE {where}").fetchone()["n"])
        return {
            "enabled": self.cfg["enabled"],
            "counts": counts,
            "last_consolidation_at": self._learning_state().get("last_consolidation_at"),
            "personal": True,
            "local_only": True,
        }
