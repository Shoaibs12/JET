"""BRICK 6 — optional Supabase sync for JET (local-first, encrypted, opt-in).

Design rules (see learning.md):
- JET stays local-first: SQLite on the laptop is the source of truth. Sync is
  an optional mirror for the Android companion, never a requirement.
- Disabled cleanly unless SUPABASE_URL, SUPABASE_KEY and SYNC_PASSPHRASE are
  all present in `.env` (keys live in `.env` only, never in config.json,
  never logged, never synced). Without them every entry point returns a
  plain ``{"enabled": False, "reason": ...}`` status instead of raising.
- Client-side encryption BEFORE upload: each record payload is encrypted
  with AES-256-GCM under a key derived from SYNC_PASSPHRASE via
  PBKDF2-HMAC-SHA256. Supabase only ever stores ciphertext envelopes plus
  non-sensitive routing metadata (collection, record id, updated_at,
  device id, tombstone flag). If the optional ``cryptography`` package is
  missing, sync refuses to upload rather than sending plaintext.
- NEVER synced (denylist, enforced by :func:`sanitize_payload`): raw audio,
  voiceprints / speaker embeddings, files and file paths, API keys, tokens,
  passwords/passphrases, and anything under a non-allowlisted collection.
- Conflict resolution is last-writer-wins on ``updated_at`` (epoch seconds),
  tie-broken deterministically by ``device_id``. Deletions travel as
  tombstones so they win/lose by the same rule.
- Cross-device commands are HMAC-SHA256 signed with a key derived from the
  passphrase (separate label from the encryption key), carry an expiry and
  a nonce, and are verified constant-time before execution. A command that
  fails verification must never run.
- Offline queue: failed pushes are persisted (ciphertext rows only) to a
  small JSON queue file and retried by :meth:`SyncClient.flush_queue`.

Only the Python standard library is required; ``cryptography`` is an
optional import (see requirements.txt note). HTTP goes through an
injectable transport callable so tests mock the network completely.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:  # Optional: without it sync is honestly disabled, never plaintext.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    ENCRYPTION_AVAILABLE = True
except Exception:  # pragma: no cover - exercised by forcing the flag in tests
    AESGCM = None  # type: ignore[assignment]
    ENCRYPTION_AVAILABLE = False

BASE_DIR = Path(__file__).resolve().parent.parent
ENV_PATH = BASE_DIR / ".env"
CONFIG_PATH = BASE_DIR / "config.json"
DEFAULT_QUEUE_PATH = BASE_DIR / ".sync_queue.json"

# Only these collections may ever leave the device.
ALLOWED_COLLECTIONS = ("facts", "reminders", "routines", "settings", "summaries", "commands")

# Keys (normalised: lower-case, non-alphanumerics stripped) that are stripped
# from every payload recursively before encryption/upload.
_DENY_KEYS = {
    "audio", "rawaudio", "audiocontent", "audiobytes", "recording", "recordings",
    "voiceprint", "voiceprints", "speakerembedding", "embedding", "embeddings",
    "file", "files", "filepath", "filepaths", "path", "paths", "localpath",
    "apikey", "apikeys", "accesstoken", "refreshtoken", "token", "tokens",
    "secret", "secrets", "password", "passphrase", "syncpassphrase",
    "supabasekey", "supabaseurl", "groqapikey", "geminiapikey",
    "openrouterapikey", "authorization", "cookie", "cookies", "env",
    "privatekey", "credential", "credentials",
}
# Suffix rules catch e.g. "groq_api_key", "session_token", "db_password".
_DENY_SUFFIXES = ("apikey", "token", "secret", "password", "passphrase", "voiceprint")
# Value shapes that look like live credentials even under an innocent key.
_SECRET_VALUE_RE = re.compile(
    r"^(gsk_[A-Za-z0-9]{10,}|sk-[A-Za-z0-9]{10,}|sbp_[A-Za-z0-9]{10,}"
    r"|eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})$"
)

# Defaults live in code (not config.json) so concurrent brick work cannot
# conflict; a "sync" section in config.json, if present, overrides these.
DEFAULT_SYNC_SETTINGS: dict[str, Any] = {
    "enabled": True,  # still gated by the three .env values below
    "device_id": "",  # blank -> derived from hostname
    "collections": list(ALLOWED_COLLECTIONS),
    "poll_interval_sec": 60,
    "queue_path": "",  # blank -> DEFAULT_QUEUE_PATH
    "max_queue": 1000,
    "command_ttl_sec": 300,
}

_PBKDF2_ITERATIONS = 200_000
_TABLE = "jet_sync_records"


class SyncError(Exception):
    """Sync operation failed in a way the caller should surface honestly."""


class SyncDisabled(SyncError):
    """Sync is not configured/available; ``reason`` says exactly why."""


def _normalise_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _is_denied_key(key: Any) -> bool:
    norm = _normalise_key(key)
    return norm in _DENY_KEYS or norm.endswith(_DENY_SUFFIXES)


def sanitize_payload(payload: Any) -> tuple[Any, list[str]]:
    """Return (clean_payload, dropped_key_paths).

    Recursively strips denylisted keys, raw bytes, and credential-shaped
    string values. This is the hard privacy gate: whatever it drops can
    never reach encryption, the queue, or the network.
    """
    dropped: list[str] = []

    def walk(value: Any, trail: str) -> Any:
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                here = f"{trail}.{k}" if trail else str(k)
                if _is_denied_key(k):
                    dropped.append(here)
                    continue
                cleaned = walk(v, here)
                if cleaned is not _DROP:
                    out[str(k)] = cleaned
            return out
        if isinstance(value, (list, tuple)):
            return [c for c in (walk(v, trail) for v in value) if c is not _DROP]
        if isinstance(value, (bytes, bytearray, memoryview)):
            dropped.append(trail or "<bytes>")
            return _DROP
        if isinstance(value, str) and _SECRET_VALUE_RE.match(value.strip()):
            dropped.append(trail or "<secret-value>")
            return _DROP
        return value

    result = walk(payload, "")
    return ({} if result is _DROP else result), dropped


class _Drop:
    pass


_DROP = _Drop()


def _read_env_file(path: Path = ENV_PATH) -> dict[str, str]:
    """Minimal .env reader. Per learning.md Lesson 24, .env wins over the
    process environment (stale OS vars must not shadow it)."""
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def load_sync_settings(config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge DEFAULT_SYNC_SETTINGS with config.json's optional sync section."""
    settings = dict(DEFAULT_SYNC_SETTINGS)
    if config is None:
        try:
            config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config = {}
    section = config.get("sync") if isinstance(config, dict) else None
    if isinstance(section, dict):
        settings.update({k: v for k, v in section.items() if k in DEFAULT_SYNC_SETTINGS})
    cols = [c for c in settings.get("collections", []) if c in ALLOWED_COLLECTIONS]
    settings["collections"] = cols or list(ALLOWED_COLLECTIONS)
    if not settings.get("device_id"):
        host = re.sub(r"[^a-z0-9-]+", "-", socket.gethostname().lower()).strip("-")
        settings["device_id"] = f"laptop-{host or 'jet'}"
    return settings


@dataclass
class SyncClient:
    """Supabase REST sync client. Construct via :func:`from_env` normally.

    ``transport(method, url, headers, json_body) -> (status, parsed_json)``
    is injectable for tests; the default uses urllib (no extra deps).
    """

    supabase_url: str = ""
    supabase_key: str = ""
    passphrase: str = ""
    settings: dict[str, Any] = field(default_factory=load_sync_settings)
    transport: Callable[..., tuple[int, Any]] | None = None
    _last_error: str = ""
    _last_sync_at: float = 0.0

    # -- construction / status -------------------------------------------------
    @classmethod
    def from_env(
        cls,
        env: dict[str, str] | None = None,
        settings: dict[str, Any] | None = None,
        transport: Callable[..., tuple[int, Any]] | None = None,
    ) -> "SyncClient":
        merged = dict(os.environ)
        merged.update(_read_env_file())  # .env wins (Lesson 24)
        if env is not None:
            merged.update(env)
        return cls(
            supabase_url=(merged.get("SUPABASE_URL") or "").rstrip("/"),
            supabase_key=merged.get("SUPABASE_KEY") or "",
            passphrase=merged.get("SYNC_PASSPHRASE") or "",
            settings=settings if settings is not None else load_sync_settings(),
            transport=transport,
        )

    @property
    def device_id(self) -> str:
        return str(self.settings.get("device_id") or "laptop-jet")

    def disabled_reason(self) -> str:
        if not self.settings.get("enabled", True):
            return "sync disabled in settings"
        missing = [
            name
            for name, val in (
                ("SUPABASE_URL", self.supabase_url),
                ("SUPABASE_KEY", self.supabase_key),
                ("SYNC_PASSPHRASE", self.passphrase),
            )
            if not val
        ]
        if missing:
            return "missing " + ", ".join(missing) + " in .env"
        if not ENCRYPTION_AVAILABLE:
            return "cryptography package not installed (refusing plaintext upload)"
        return ""

    @property
    def enabled(self) -> bool:
        return not self.disabled_reason()

    def status(self) -> dict[str, Any]:
        """Diagnostics-safe status: booleans/counts only, never secret values."""
        reason = self.disabled_reason()
        return {
            "enabled": not reason,
            "reason": reason,
            "configured": {
                "supabase_url": bool(self.supabase_url),
                "supabase_key": bool(self.supabase_key),
                "sync_passphrase": bool(self.passphrase),
            },
            "encryption_available": ENCRYPTION_AVAILABLE,
            "encryption": "AES-256-GCM + PBKDF2-HMAC-SHA256" if ENCRYPTION_AVAILABLE else "unavailable",
            "device_id": self.device_id,
            "collections": list(self.settings.get("collections", [])),
            "queue_depth": len(self._load_queue()),
            "last_sync_at": self._last_sync_at or None,
            "last_error": self._last_error,
        }

    def _require_enabled(self) -> None:
        reason = self.disabled_reason()
        if reason:
            raise SyncDisabled(reason)

    # -- encryption -------------------------------------------------------------
    def _derive_key(self, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac(
            "sha256", self.passphrase.encode("utf-8"), salt, _PBKDF2_ITERATIONS, dklen=32
        )

    def encrypt_payload(self, collection: str, record_id: str, payload: Any) -> dict[str, Any]:
        self._require_enabled()
        salt, nonce = secrets.token_bytes(16), secrets.token_bytes(12)
        plaintext = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        aad = f"jet-sync-v1:{collection}:{record_id}".encode("utf-8")
        ciphertext = AESGCM(self._derive_key(salt)).encrypt(nonce, plaintext, aad)
        b64 = lambda b: base64.b64encode(b).decode("ascii")  # noqa: E731
        return {
            "v": 1, "alg": "AES-256-GCM", "kdf": "PBKDF2-HMAC-SHA256",
            "iterations": _PBKDF2_ITERATIONS,
            "salt": b64(salt), "nonce": b64(nonce), "ciphertext": b64(ciphertext),
        }

    def decrypt_payload(self, collection: str, record_id: str, envelope: dict[str, Any]) -> Any:
        self._require_enabled()
        if envelope.get("alg") != "AES-256-GCM" or int(envelope.get("v", 0)) != 1:
            raise SyncError(f"unsupported envelope alg/v: {envelope.get('alg')}/{envelope.get('v')}")
        b64d = lambda s: base64.b64decode(str(s).encode("ascii"))  # noqa: E731
        key = hashlib.pbkdf2_hmac(
            "sha256", self.passphrase.encode("utf-8"), b64d(envelope["salt"]),
            int(envelope.get("iterations", _PBKDF2_ITERATIONS)), dklen=32,
        )
        aad = f"jet-sync-v1:{collection}:{record_id}".encode("utf-8")
        try:
            plaintext = AESGCM(key).decrypt(b64d(envelope["nonce"]), b64d(envelope["ciphertext"]), aad)
        except Exception as exc:  # wrong passphrase / tampered ciphertext
            raise SyncError("decryption failed (wrong SYNC_PASSPHRASE or tampered record)") from exc
        return json.loads(plaintext.decode("utf-8"))

    # -- records ------------------------------------------------------------------
    def make_record(
        self,
        collection: str,
        record_id: str,
        payload: Any,
        updated_at: float | None = None,
        deleted: bool = False,
    ) -> dict[str, Any]:
        """Sanitize + encrypt one record into its uploadable row shape."""
        if collection not in ALLOWED_COLLECTIONS:
            raise SyncError(f"collection not allowlisted for sync: {collection!r}")
        if collection not in self.settings.get("collections", ALLOWED_COLLECTIONS):
            raise SyncError(f"collection disabled in sync settings: {collection!r}")
        clean, _dropped = sanitize_payload({} if deleted else payload)
        return {
            "collection": collection,
            "record_id": str(record_id),
            "updated_at": float(updated_at if updated_at is not None else time.time()),
            "device_id": self.device_id,
            "deleted": bool(deleted),
            "envelope": self.encrypt_payload(collection, str(record_id), clean),
        }

    @staticmethod
    def lww_winner(local: dict[str, Any] | None, remote: dict[str, Any] | None) -> dict[str, Any] | None:
        """Last-writer-wins; exact timestamp ties break by device_id so every
        device converges on the same winner without coordination."""
        if local is None:
            return remote
        if remote is None:
            return local
        local_key = (float(local.get("updated_at", 0)), str(local.get("device_id", "")))
        remote_key = (float(remote.get("updated_at", 0)), str(remote.get("device_id", "")))
        return remote if remote_key > local_key else local

    # -- HTTP (Supabase PostgREST) --------------------------------------------------
    def _request(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        url = f"{self.supabase_url}/rest/v1/{path}"
        headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "Content-Type": "application/json",
        }
        if method == "POST":
            headers["Prefer"] = "resolution=merge-duplicates,return=minimal"
        if self.transport is not None:
            return self.transport(method, url, headers, body)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - user-configured URL
                raw = resp.read().decode("utf-8", "ignore")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "ignore")
            try:
                return exc.code, json.loads(raw) if raw else None
            except ValueError:
                return exc.code, {"error": raw[:200]}

    def push_records(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Upsert encrypted rows; on any failure they land in the offline queue."""
        if not self.enabled:
            return {"enabled": False, "reason": self.disabled_reason(), "pushed": 0, "queued": 0}
        if not rows:
            return {"enabled": True, "pushed": 0, "queued": 0}
        path = f"{_TABLE}?on_conflict=collection,record_id"
        try:
            status, data = self._request("POST", path, rows)
        except Exception as exc:  # offline / DNS / timeout -> queue, don't lose
            self._last_error = f"push failed: {type(exc).__name__}"
            queued = self._enqueue(rows)
            return {"enabled": True, "pushed": 0, "queued": queued, "error": self._last_error}
        if 200 <= status < 300:
            self._last_sync_at, self._last_error = time.time(), ""
            return {"enabled": True, "pushed": len(rows), "queued": 0}
        self._last_error = f"push HTTP {status}: {str(data)[:160]}"
        return {"enabled": True, "pushed": 0, "queued": self._enqueue(rows), "error": self._last_error}

    def pull_records(self, since: float = 0.0) -> list[dict[str, Any]]:
        """Fetch rows newer than ``since`` (ciphertext; decrypt via apply_remote)."""
        self._require_enabled()
        query = urllib.parse.urlencode(
            {"select": "*", "updated_at": f"gt.{float(since)}", "order": "updated_at.asc"}
        )
        status, data = self._request("GET", f"{_TABLE}?{query}")
        if not (200 <= status < 300) or not isinstance(data, list):
            self._last_error = f"pull HTTP {status}: {str(data)[:160]}"
            raise SyncError(self._last_error)
        self._last_sync_at, self._last_error = time.time(), ""
        return [r for r in data if r.get("collection") in ALLOWED_COLLECTIONS]

    def apply_remote(
        self,
        remote_rows: list[dict[str, Any]],
        local_index: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Decrypt remote rows that win LWW against ``local_index``.

        Returns [{collection, record_id, payload, updated_at, device_id,
        deleted}] for the caller to apply to SQLite. Rows from this device
        and rows that lose LWW are skipped; undecryptable rows are reported
        in ``skipped`` entries instead of raising (one bad row must not
        block the rest).
        """
        local_index = local_index or {}
        applied: list[dict[str, Any]] = []
        for row in remote_rows:
            key = (str(row.get("collection")), str(row.get("record_id")))
            if row.get("device_id") == self.device_id:
                continue
            if self.lww_winner(local_index.get(key), row) is not row:
                continue
            try:
                payload = self.decrypt_payload(key[0], key[1], row.get("envelope") or {})
            except SyncError as exc:
                applied.append({**dict(zip(("collection", "record_id"), key)), "skipped": str(exc)})
                continue
            applied.append({
                "collection": key[0], "record_id": key[1], "payload": payload,
                "updated_at": float(row.get("updated_at", 0)),
                "device_id": str(row.get("device_id", "")),
                "deleted": bool(row.get("deleted")),
            })
        return applied

    # -- offline queue ---------------------------------------------------------------
    @property
    def _queue_path(self) -> Path:
        raw = str(self.settings.get("queue_path") or "")
        return Path(raw) if raw else DEFAULT_QUEUE_PATH

    def _load_queue(self) -> list[dict[str, Any]]:
        try:
            data = json.loads(self._queue_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def _save_queue(self, queue: list[dict[str, Any]]) -> None:
        cap = int(self.settings.get("max_queue", 1000))
        try:
            self._queue_path.write_text(json.dumps(queue[-cap:]), encoding="utf-8")
        except OSError as exc:
            self._last_error = f"queue write failed: {type(exc).__name__}"

    def _enqueue(self, rows: list[dict[str, Any]]) -> int:
        queue = self._load_queue()
        by_key = {(r.get("collection"), r.get("record_id")): r for r in queue}
        for row in rows:  # newer push of same record replaces queued older one
            by_key[(row.get("collection"), row.get("record_id"))] = row
        queue = list(by_key.values())
        self._save_queue(queue)
        return len(rows)

    def flush_queue(self) -> dict[str, Any]:
        if not self.enabled:
            return {"enabled": False, "reason": self.disabled_reason(), "flushed": 0,
                    "remaining": len(self._load_queue())}
        queue = self._load_queue()
        if not queue:
            return {"enabled": True, "flushed": 0, "remaining": 0}
        self._save_queue([])  # push_records re-queues on failure
        result = self.push_records(queue)
        return {"enabled": True, "flushed": result.get("pushed", 0),
                "remaining": len(self._load_queue()), "error": result.get("error", "")}

    # -- cross-device commands (HMAC signed) ------------------------------------------
    def _command_key(self) -> bytes:
        # Separate label from the encryption KDF so the two keys never coincide.
        return hmac.new(
            self.passphrase.encode("utf-8"), b"jet-sync-command-signing-v1", hashlib.sha256
        ).digest()

    @staticmethod
    def _canonical(obj: Any) -> bytes:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    def sign_command(self, action: str, args: dict[str, Any] | None = None,
                     target_device: str = "", ttl_sec: float | None = None) -> dict[str, Any]:
        """Build a signed command payload (then sync it via make_record)."""
        self._require_enabled()
        clean_args, _ = sanitize_payload(args or {})
        now = time.time()
        command = {
            "action": str(action), "args": clean_args,
            "from_device": self.device_id, "target_device": str(target_device),
            "issued_at": now,
            "expires_at": now + float(ttl_sec if ttl_sec is not None
                                      else self.settings.get("command_ttl_sec", 300)),
            "nonce": secrets.token_hex(16),
        }
        command["signature"] = hmac.new(
            self._command_key(), self._canonical(command), hashlib.sha256
        ).hexdigest()
        return command

    def verify_command(
        self, command: dict[str, Any], seen_nonces: set[str] | None = None,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """(ok, reason). Checks signature, expiry, target and replay nonce."""
        if not self.passphrase:
            return False, "SYNC_PASSPHRASE not configured"
        signature = str(command.get("signature") or "")
        unsigned = {k: v for k, v in command.items() if k != "signature"}
        expected = hmac.new(self._command_key(), self._canonical(unsigned), hashlib.sha256).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            return False, "bad signature"
        moment = float(now if now is not None else time.time())
        if moment > float(command.get("expires_at", 0)):
            return False, "command expired"
        target = str(command.get("target_device") or "")
        if target and target != self.device_id:
            return False, f"command targets {target}, not {self.device_id}"
        nonce = str(command.get("nonce") or "")
        if seen_nonces is not None:
            if not nonce or nonce in seen_nonces:
                return False, "replayed or missing nonce"
            seen_nonces.add(nonce)
        return True, "ok"

    # -- convenience: collect + one sync round -----------------------------------------
    def collect_local_records(
        self,
        memory_store: Any = None,
        routines: list[dict[str, Any]] | None = None,
        settings_payload: dict[str, Any] | None = None,
        summaries: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Build encrypted rows from MemoryStore (duck-typed) + extras.

        Facts keep title/content/tags only — sanitize_payload strips the
        local ``file_path``. Messages/action_log are deliberately not synced.
        """
        rows: list[dict[str, Any]] = []
        wanted = set(self.settings.get("collections", ALLOWED_COLLECTIONS))
        if memory_store is not None and "facts" in wanted:
            for fact in memory_store.list_facts(limit=500):
                rows.append(self.make_record("facts", f"fact-{fact['id']}", fact))
        if memory_store is not None and "reminders" in wanted:
            for rem in memory_store.get_pending_reminders():
                rows.append(self.make_record("reminders", f"reminder-{rem['id']}", rem))
        for name, items in (("routines", routines), ("summaries", summaries)):
            if items and name in wanted:
                for i, item in enumerate(items):
                    rid = str(item.get("id") or f"{name[:-1]}-{i}")
                    rows.append(self.make_record(name, rid, item))
        if settings_payload and "settings" in wanted:
            rows.append(self.make_record("settings", "jet-settings", settings_payload))
        return rows

    def sync_once(self, local_rows: list[dict[str, Any]] | None = None,
                  since: float = 0.0) -> dict[str, Any]:
        """Flush queue, push local rows, pull remote. Never raises for the
        disabled case; network errors are reported, not hidden."""
        if not self.enabled:
            return {"enabled": False, "reason": self.disabled_reason()}
        flushed = self.flush_queue()
        pushed = self.push_records(local_rows or [])
        try:
            remote = self.pull_records(since=since)
            pull_error = ""
        except SyncError as exc:
            remote, pull_error = [], str(exc)
        return {
            "enabled": True, "flushed": flushed, "push": pushed,
            "remote_rows": remote, "pull_error": pull_error,
            "queue_depth": len(self._load_queue()),
        }


def get_sync_status(client: SyncClient | None = None) -> dict[str, Any]:
    """Diagnostics entry point (EDITH/server can call this without secrets)."""
    return (client or SyncClient.from_env()).status()
