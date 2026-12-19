"""Multi-provider LLM brain with privacy routing, personality modes, 429 cooldowns, token economy, and Ollama fallback."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import re
import threading
import time
from typing import Any, Awaitable, Callable, Mapping
import uuid

try:
    from groq import APIStatusError, AuthenticationError, Groq, RateLimitError
except ImportError:  # Linux test environment without deps
    Groq = None  # type: ignore
    class APIStatusError(Exception):  # type: ignore
        pass
    class AuthenticationError(APIStatusError):  # type: ignore
        pass
    class RateLimitError(APIStatusError):  # type: ignore
        pass
try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

from core.config import (
    FORBIDDEN_GROQ_MODELS,
    get_gemini_api_key,
    get_groq_api_key,
    get_openrouter_api_key,
    load_config,
)
from core.context import SessionContext
from core.memory import MemoryStore, utc_today
from core.personality import (
    build_mode_directive,
    build_static_identity_prefix,
    detect_humour_feedback,
    format_spoken_reply,
    get_humour_feedback,
    record_humour_feedback,
    select_effective_mode,
)
from core.learning_engine import LearningEngine
from core.tools import bind_session_context, execute_tool, get_llm_tool_schemas, get_tool_spec

MAX_TOOL_STEPS = 8
MAX_429_RETRIES_PER_REQUEST = 1
MAX_HISTORY_TURNS = 10

EmitFn = Callable[[dict[str, Any]], Awaitable[None]]
ConfirmFn = Callable[[str, dict[str, Any]], Awaitable[bool]]

_PRIVACY_TOOL_NAMES = {
    "find_files",
    "open_file",
    "read_text_file",
    "read_document",
    "create_document",
    "edit_document",
    "create_note",
    "set_reminder",
    "list_open_windows",
    "take_screenshot",
    # Brick 5: learned memory / routines / offers are personal, local only.
    "remember_fact",
    "forget_fact",
    "correct_fact",
    "recall_memory",
    "propose_routine",
    "approve_routine",
    "run_routine",
    "offer_feedback",
    # Brick 7 screen tools (personal by definition).
    "read_screen",
    "describe_screen",
}

_MEMORY_CUE_RE = re.compile(
    r"\b(remember|forget|recall|routine|routines|what do you know about me|"
    r"proactive offer|offer_feedback)\b",
    re.I,
)


class RateLimitTracker:
    """Thread-safe tracker for per-model rate-limit headers, cooldown windows, and tool-format quarantine."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._models: dict[str, dict[str, Any]] = {}

    def reset(self) -> None:
        with self._lock:
            self._models.clear()

    @staticmethod
    def _parse_int(val: Any) -> int | None:
        if val is None:
            return None
        try:
            return int(float(str(val).strip()))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def parse_retry_after(
        headers: Mapping[str, Any] | None,
        default_sec: float = 60.0,
        exc_text: str = "",
    ) -> float:
        if headers:
            for key in ("retry-after", "Retry-After"):
                raw = headers.get(key)
                if raw is not None:
                    try:
                        return max(1.0, float(str(raw).strip()))
                    except ValueError:
                        pass
        if exc_text:
            m = re.search(r"try again in\s+(\d+(?:\.\d+)?)\s*(ms|s)\b", exc_text, re.I)
            if m:
                val = float(m.group(1))
                if m.group(2).lower() == "ms":
                    val /= 1000.0
                return max(1.0, min(60.0, val))
        return default_sec

    def _ensure(self, model: str) -> dict[str, Any]:
        entry = self._models.get(model)
        if entry is None:
            entry = {
                "cooldown_until": 0.0,
                "remaining_requests": None,
                "remaining_tokens": None,
                "reset_requests": None,
                "last_429_at": None,
                "is_daily_exhausted": False,
                "tool_format_failures": 0,
                "chat_only": False,
                "last_tool_failure": None,
            }
            self._models[model] = entry
        return entry

    def record_headers(self, model: str, headers: Mapping[str, Any] | None) -> None:
        if not headers:
            return
        lower_h = {str(k).lower(): v for k, v in headers.items()}
        with self._lock:
            entry = self._ensure(model)
            rem_req = self._parse_int(
                lower_h.get("x-ratelimit-remaining-requests")
                if lower_h.get("x-ratelimit-remaining-requests") is not None
                else lower_h.get("x-ratelimit-remaining")
            )
            rem_tok = self._parse_int(lower_h.get("x-ratelimit-remaining-tokens"))
            if rem_req is not None:
                entry["remaining_requests"] = rem_req
            if rem_tok is not None:
                entry["remaining_tokens"] = rem_tok
            reset_hdr = lower_h.get("x-ratelimit-reset-requests") or lower_h.get("x-ratelimit-reset")
            if reset_hdr is not None:
                entry["reset_requests"] = str(reset_hdr)

    def mark_cooldown(
        self,
        model: str,
        retry_after_sec: float,
        headers: Mapping[str, Any] | None = None,
        is_tpm_only: bool = False,
    ) -> float:
        self.record_headers(model, headers)
        until = time.time() + max(1.0, float(retry_after_sec))
        with self._lock:
            entry = self._ensure(model)
            entry["cooldown_until"] = until
            entry["last_429_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            if entry["remaining_requests"] is None and not is_tpm_only:
                entry["remaining_requests"] = 0
            if is_tpm_only:
                entry["is_daily_exhausted"] = False
            else:
                entry["is_daily_exhausted"] = bool(entry["remaining_requests"] == 0 or retry_after_sec > 45.0)
        return until

    def record_tool_failure(self, model_key: str, reason: str = "") -> bool:
        """Increment tool format failure counter; marks model chat-only after 2 failures."""
        with self._lock:
            entry = self._ensure(model_key)
            entry["tool_format_failures"] = int(entry.get("tool_format_failures", 0)) + 1
            entry["last_tool_failure"] = str(reason or "tool format failure")[:160]
            if entry["tool_format_failures"] >= 2 and not entry.get("chat_only"):
                entry["chat_only"] = True
                return True
            return bool(entry.get("chat_only"))

    def reset_tool_failures(self, model_key: str) -> None:
        with self._lock:
            entry = self._ensure(model_key)
            entry["tool_format_failures"] = 0

    def is_chat_only(self, model_key: str) -> bool:
        with self._lock:
            entry = self._models.get(model_key)
            return bool(entry and entry.get("chat_only"))

    def get_shortest_tpm_wait_sec(self, models: list[str]) -> float | None:
        """If models are only paused by per-minute TPM caps (daily requests remain), return wait seconds."""
        now = time.time()
        waits: list[float] = []
        with self._lock:
            for m in models:
                entry = self._models.get(m)
                if not entry:
                    return 0.0
                rem = float(entry.get("cooldown_until", 0.0)) - now
                if rem <= 0:
                    return 0.0
                rem_req = entry.get("remaining_requests")
                if not entry.get("is_daily_exhausted", True) and rem <= 48.0 and (rem_req is None or rem_req > 0):
                    waits.append(rem)
        return min(waits) if waits else None

    def is_cooling_down(self, model: str) -> bool:
        with self._lock:
            entry = self._models.get(model)
            if not entry:
                return False
            return time.time() < float(entry.get("cooldown_until", 0.0))

    def get_model_state(self, model: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            entry = self._models.get(model, {})
            until = float(entry.get("cooldown_until", 0.0))
            rem_sec = max(0, int(round(until - now))) if until > now else 0
            return {
                "cooling_down": until > now,
                "cooldown_remaining_sec": rem_sec,
                "remaining_requests": entry.get("remaining_requests"),
                "remaining_tokens": entry.get("remaining_tokens"),
                "reset_requests": entry.get("reset_requests"),
                "last_429_at": entry.get("last_429_at"),
                "tool_format_failures": int(entry.get("tool_format_failures", 0)),
                "chat_only": bool(entry.get("chat_only", False)),
            }


rate_limits = RateLimitTracker()

_GROQ_AUTH_LOCK = threading.RLock()
_GROQ_AUTH_CACHE: dict[str, Any] | None = None

_PROVIDER_HEALTH_LOCK = threading.RLock()
_PROVIDER_AUTH_CACHE: dict[str, dict[str, Any]] = {}


def reset_groq_validation_cache() -> None:
    global _GROQ_AUTH_CACHE
    with _GROQ_AUTH_LOCK:
        _GROQ_AUTH_CACHE = None
    with _PROVIDER_HEALTH_LOCK:
        _PROVIDER_AUTH_CACHE.pop("groq", None)


def mark_groq_auth_invalid(error_msg: str = "Groq rejected GROQ_API_KEY (401 invalid_api_key)") -> None:
    global _GROQ_AUTH_CACHE
    with _GROQ_AUTH_LOCK:
        _GROQ_AUTH_CACHE = {
            "groq_key_present": bool(get_groq_api_key()),
            "groq_validated": False,
            "status": "invalid_api_key",
            "error": error_msg,
        }


def validate_groq_key_once(force: bool = False) -> dict[str, Any]:
    """Validate GROQ_API_KEY once via lightweight authenticated models.list() and cache result."""
    global _GROQ_AUTH_CACHE
    groq_key = get_groq_api_key()
    with _GROQ_AUTH_LOCK:
        if _GROQ_AUTH_CACHE is not None and not force and _GROQ_AUTH_CACHE.get("groq_key_present") == bool(groq_key):
            return dict(_GROQ_AUTH_CACHE)

    if not groq_key:
        res = {
            "groq_key_present": False,
            "groq_validated": False,
            "status": "missing_key",
            "error": "GROQ_API_KEY is not set in .env",
        }
        with _GROQ_AUTH_LOCK:
            _GROQ_AUTH_CACHE = res
        return dict(res)

    try:
        client = Groq(api_key=groq_key, timeout=6.0, max_retries=0)
        client.models.list()
        res = {
            "groq_key_present": True,
            "groq_validated": True,
            "status": "ready",
            "error": None,
        }
    except AuthenticationError:
        res = {
            "groq_key_present": True,
            "groq_validated": False,
            "status": "invalid_api_key",
            "error": "Groq rejected GROQ_API_KEY (401 invalid_api_key)",
        }
    except APIStatusError as exc:
        status_code = getattr(exc, "status_code", None)
        res = {
            "groq_key_present": True,
            "groq_validated": False,
            "status": "invalid_api_key" if status_code == 401 else "unvalidated",
            "error": f"Groq API status {status_code}",
        }
    except Exception as exc:
        res = {
            "groq_key_present": True,
            "groq_validated": False,
            "status": "unvalidated",
            "error": str(exc),
        }

    with _GROQ_AUTH_LOCK:
        _GROQ_AUTH_CACHE = res
    return dict(res)


def get_cached_groq_validation() -> dict[str, Any]:
    """Return cached startup key validation, validating once lazily if not yet run."""
    with _GROQ_AUTH_LOCK:
        if _GROQ_AUTH_CACHE is not None and _GROQ_AUTH_CACHE.get("groq_key_present") == bool(get_groq_api_key()):
            return dict(_GROQ_AUTH_CACHE)
    return validate_groq_key_once()


def validate_openai_compat_provider_once(provider_name: str, force: bool = False) -> dict[str, Any]:
    """Lightweight startup/health validation for Gemini & OpenRouter without burning completion quota."""
    cfg = load_config()
    p_cfg = cfg.get("providers", {}).get(provider_name, {})
    if provider_name == "gemini":
        key = get_gemini_api_key()
        models_url = f"{str(p_cfg.get('base_url', 'https://generativelanguage.googleapis.com/v1beta/openai')).rstrip('/')}/models"
        env_var = "GEMINI_API_KEY"
    elif provider_name == "openrouter":
        key = get_openrouter_api_key()
        models_url = f"{str(p_cfg.get('base_url', 'https://openrouter.ai/api/v1')).rstrip('/')}/auth/key"
        env_var = "OPENROUTER_API_KEY"
    else:
        return {"key_present": False, "validated": False, "status": "unknown", "error": "Unsupported provider"}

    with _PROVIDER_HEALTH_LOCK:
        cached = _PROVIDER_AUTH_CACHE.get(provider_name)
        if cached is not None and not force and cached.get("key_present") == bool(key):
            return dict(cached)

    if not key:
        res = {"key_present": False, "validated": False, "status": "missing_key", "error": f"{env_var} is not set in .env"}
        with _PROVIDER_HEALTH_LOCK:
            _PROVIDER_AUTH_CACHE[provider_name] = res
        return dict(res)

    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(models_url, headers={"Authorization": f"Bearer {key}"})
        if resp.status_code == 200:
            res = {"key_present": True, "validated": True, "status": "ready", "error": None}
        elif resp.status_code in (401, 403):
            err_msg = f"{provider_name} rejected {env_var} (HTTP {resp.status_code})"
            try:
                body = resp.json()
                detail = body.get("error", {}).get("message") if isinstance(body, dict) else None
                if detail:
                    err_msg = f"HTTP {resp.status_code}: {detail}"
            except Exception:
                pass
            res = {"key_present": True, "validated": False, "status": "invalid_api_key", "error": err_msg}
        else:
            res = {"key_present": True, "validated": False, "status": f"http_{resp.status_code}", "error": f"HTTP {resp.status_code}"}
    except Exception as exc:
        res = {"key_present": True, "validated": False, "status": "unvalidated", "error": str(exc)}

    with _PROVIDER_HEALTH_LOCK:
        _PROVIDER_AUTH_CACHE[provider_name] = res
    return dict(res)


def _record_provider_runtime_status(provider_name: str, *, key_present: bool, validated: bool, status: str, error: str | None = None) -> None:
    with _PROVIDER_HEALTH_LOCK:
        _PROVIDER_AUTH_CACHE[provider_name] = {
            "key_present": key_present,
            "validated": validated,
            "status": status,
            "error": error,
        }


def get_groq_rotation_models(cfg: dict[str, Any] | None = None) -> list[str]:
    """Return ordered Groq chat models excluding forbidden buckets."""
    c = cfg or load_config()
    providers_groq = c.get("providers", {}).get("groq", {})
    models_cfg = c.get("models", {})
    raw = (
        providers_groq.get("models")
        or models_cfg.get("groq_models")
        or [models_cfg.get("groq_model", "openai/gpt-oss-20b"), "openai/gpt-oss-120b"]
    )
    # Respect explicit cfg['models']['groq_models'] override when caller passes partial dict in tests
    if cfg and isinstance(cfg.get("models"), dict) and "groq_models" in cfg["models"] and "providers" not in cfg:
        raw = cfg["models"]["groq_models"]
    ordered: list[str] = []
    for m in raw:
        name = str(m).strip()
        if name and name not in FORBIDDEN_GROQ_MODELS and name not in ordered:
            ordered.append(name)
    return ordered or ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]


def get_provider_models(provider: str, cfg: dict[str, Any] | None = None) -> list[str]:
    c = cfg or load_config()
    if provider == "groq":
        return get_groq_rotation_models(c)
    if provider == "ollama":
        ol_p = c.get("providers", {}).get("ollama", {})
        models = [str(m).strip() for m in (ol_p.get("models") or []) if str(m).strip()]
        return models or [str(c.get("models", {}).get("ollama_model", "phi4-mini"))]
    p_cfg = c.get("providers", {}).get(provider, {})
    return [str(m).strip() for m in (p_cfg.get("models") or []) if str(m).strip()]


def _usage_key(provider: str, model: str) -> str:
    """Groq uses bare model names in api_usage for backward compatibility; others prefix provider."""
    if provider == "groq":
        return model
    return f"{provider}:{model}"


def get_budget_snapshot(memory: MemoryStore) -> dict[str, Any]:
    """Return UTC-day multi-provider + Groq + Whisper usage merged with live rate-limit headers."""
    cfg = load_config()
    models_cfg = cfg.get("models", {})
    p_cfg = cfg.get("providers", {})
    chat_models = get_groq_rotation_models(cfg)
    stt_model = str(models_cfg.get("groq_stt_model", "whisper-large-v3-turbo"))
    per_model_limit = int(p_cfg.get("groq", {}).get("daily_limit_per_model", models_cfg.get("groq_daily_limit_per_model", 100)))
    stt_limit = int(models_cfg.get("groq_stt_daily_limit", 100))

    day = utc_today()
    db_usage = memory.get_api_usage_for_date(day)

    by_model: dict[str, dict[str, Any]] = {}
    cloud_used = 0
    groq_tokens = 0
    groq_cooling = True
    groq_chat_only: list[str] = []
    for m in chat_models:
        row = db_usage.get(m, {"requests": 0, "tokens": 0})
        live = rate_limits.get_model_state(m)
        if not live.get("cooling_down"):
            groq_cooling = False
        if rate_limits.is_chat_only(f"groq:{m}") or live.get("chat_only"):
            groq_chat_only.append(m)
        cloud_used += row["requests"]
        groq_tokens += row["tokens"]
        by_model[m] = {
            "used": row["requests"],
            "tokens": row["tokens"],
            "limit": per_model_limit,
            **live,
        }

    stt_row = db_usage.get(stt_model, {"requests": 0, "tokens": 0})
    stt_live = rate_limits.get_model_state(stt_model)
    by_model[stt_model] = {
        "used": stt_row["requests"],
        "tokens": stt_row["tokens"],
        "limit": stt_limit,
        **stt_live,
    }

    cloud_budget = len(chat_models) * per_model_limit

    providers_summary: dict[str, dict[str, Any]] = {
        "groq": {
            "enabled": bool(p_cfg.get("groq", {}).get("enabled", True)),
            "used": cloud_used,
            "tokens": groq_tokens,
            "limit": cloud_budget,
            "pct": round(cloud_used / max(1, cloud_budget), 3),
            "models": chat_models,
            "cooling_down": groq_cooling and len(chat_models) > 0,
            "chat_only_models": groq_chat_only,
            "key_present": bool(get_groq_api_key()),
            "privacy": "private_tools_ok",
        }
    }

    for pname in ("gemini", "openrouter"):
        sub_cfg = p_cfg.get(pname, {})
        sub_models = get_provider_models(pname, cfg)
        sub_limit = int(sub_cfg.get("daily_limit", 250 if pname == "gemini" else 50))
        sub_used = 0
        sub_tokens = 0
        rem_reqs: list[int] = []
        rem_toks: list[int] = []
        chat_only_list: list[str] = []
        any_cool = len(sub_models) > 0
        for m in sub_models:
            ukey = _usage_key(pname, m)
            row = db_usage.get(ukey, {"requests": 0, "tokens": 0})
            live = rate_limits.get_model_state(ukey)
            sub_used += row["requests"]
            sub_tokens += row["tokens"]
            if not live.get("cooling_down"):
                any_cool = False
            if rate_limits.is_chat_only(ukey) or live.get("chat_only"):
                chat_only_list.append(m)
            if live.get("remaining_requests") is not None:
                rem_reqs.append(int(live["remaining_requests"]))
            if live.get("remaining_tokens") is not None:
                rem_toks.append(int(live["remaining_tokens"]))
            by_model[ukey] = {
                "used": row["requests"],
                "tokens": row["tokens"],
                "limit": sub_limit,
                **live,
            }
        has_key = bool(get_gemini_api_key() if pname == "gemini" else get_openrouter_api_key())
        privacy_tag = (
            "non_personal_only"
            if pname == "gemini"
            else ("non_personal_only" if p_cfg.get("openrouter_privacy_filter", True) else "user_unlocked")
        )
        providers_summary[pname] = {
            "enabled": bool(sub_cfg.get("enabled", True)),
            "used": sub_used,
            "tokens": sub_tokens,
            "limit": sub_limit,
            "pct": round(sub_used / max(1, sub_limit), 3),
            "models": sub_models,
            "cooling_down": any_cool,
            "remaining_requests": min(rem_reqs) if rem_reqs else None,
            "remaining_tokens": min(rem_toks) if rem_toks else None,
            "chat_only_models": chat_only_list,
            "key_present": has_key,
            "privacy": privacy_tag,
        }

    ol_models = get_provider_models("ollama", cfg)
    ol_used = sum(db_usage.get(_usage_key("ollama", m), {}).get("requests", 0) for m in ol_models)
    ol_tokens = sum(db_usage.get(_usage_key("ollama", m), {}).get("tokens", 0) for m in ol_models)
    providers_summary["ollama"] = {
        "enabled": bool(p_cfg.get("ollama", {}).get("enabled", True)),
        "used": ol_used,
        "tokens": ol_tokens,
        "limit": None,
        "pct": 0.0,
        "models": ol_models,
        "cooling_down": False,
        "chat_only_models": [m for m in ol_models if rate_limits.is_chat_only(_usage_key("ollama", m))],
        "key_present": True,
        "privacy": "local_offline",
    }

    return {
        "date_utc": day,
        "cloud_used": cloud_used,
        "cloud_budget": cloud_budget,
        "whisper_used": stt_row["requests"],
        "whisper_budget": stt_limit,
        "by_model": by_model,
        "providers": providers_summary,
        "order": list(p_cfg.get("order", ["groq", "gemini", "openrouter", "ollama"])),
        "privacy_filter": bool(p_cfg.get("privacy_filter", True)),
        "openrouter_privacy_filter": bool(p_cfg.get("openrouter_privacy_filter", True)),
        "budget_guard_threshold": float(p_cfg.get("budget_guard_threshold", 0.80)),
    }


def check_budget_warnings(memory: MemoryStore) -> list[str]:
    """Emit at most one 80% budget warning per UTC day for Groq, Whisper, or other providers."""
    snap = get_budget_snapshot(memory)
    day = snap["date_utc"]
    warnings: list[str] = []

    chat_budget = max(1, snap["cloud_budget"])
    if snap["cloud_used"] >= int(0.8 * chat_budget):
        if memory.get_state("budget_warn_chat_date") != day:
            memory.set_state("budget_warn_chat_date", day)
            warnings.append(
                f"Warning: Cloud LLM usage has reached {snap['cloud_used']}/{chat_budget} requests today (80%+ of daily UTC budget)."
            )

    stt_budget = max(1, snap["whisper_budget"])
    if snap["whisper_used"] >= int(0.8 * stt_budget):
        if memory.get_state("budget_warn_whisper_date") != day:
            memory.set_state("budget_warn_whisper_date", day)
            warnings.append(
                f"Warning: Cloud Whisper STT usage has reached {snap['whisper_used']}/{stt_budget} requests today (80%+ of daily UTC budget)."
            )

    for pname in ("gemini", "openrouter"):
        ps = snap.get("providers", {}).get(pname, {})
        plim = int(ps.get("limit") or 0)
        pused = int(ps.get("used") or 0)
        if plim > 0 and pused >= int(0.8 * plim):
            skey = f"budget_warn_{pname}_date"
            if memory.get_state(skey) != day:
                memory.set_state(skey, day)
                warnings.append(
                    f"Warning: {pname.capitalize()} usage reached {pused}/{plim} requests today (80%+)."
                )

    return warnings


def build_system_prompt() -> str:
    """Static, byte-identical cacheable system prompt shared across all LLM providers."""
    return build_static_identity_prefix()


async def check_providers_health() -> dict[str, Any]:
    """Check Groq, Gemini, OpenRouter, and Ollama availability and key validity."""
    cfg = load_config()
    models = cfg.get("models", {})
    p_cfg = cfg.get("providers", {})
    groq_val = await asyncio.to_thread(get_cached_groq_validation)
    gem_val = await asyncio.to_thread(validate_openai_compat_provider_once, "gemini")
    or_val = await asyncio.to_thread(validate_openai_compat_provider_once, "openrouter")

    groq_models = get_groq_rotation_models(cfg)
    ollama_url = str(models.get("ollama_url", "http://localhost:11434")).rstrip("/")
    ollama_model = models.get("ollama_model", "phi4-mini")

    ollama_status: dict[str, Any] = {
        "enabled": bool(p_cfg.get("ollama", {}).get("enabled", True)),
        "available": False,
        "url": ollama_url,
        "model": ollama_model,
        "model_ready": False,
        "status": "not installed or not running",
    }
    try:
        async with httpx.AsyncClient(timeout=0.8) as client:
            resp = await client.get(f"{ollama_url}/api/tags")
            if resp.status_code == 200:
                data = resp.json()
                names = [str(m.get("name", "")) for m in data.get("models", [])]
                has_model = any(n == ollama_model or n.startswith(f"{ollama_model}:") for n in names)
                ollama_status = {
                    "enabled": bool(p_cfg.get("ollama", {}).get("enabled", True)),
                    "available": True,
                    "url": ollama_url,
                    "model": ollama_model,
                    "model_ready": has_model,
                    "status": "online" if has_model else f"online (model {ollama_model} not pulled)",
                }
            else:
                ollama_status["status"] = f"HTTP {resp.status_code}"
    except Exception:
        ollama_status["status"] = "not installed or not running"

    return {
        "order": list(p_cfg.get("order", ["groq", "gemini", "openrouter", "ollama"])),
        "groq": {
            "enabled": bool(p_cfg.get("groq", {}).get("enabled", True)),
            "groq_key_present": groq_val["groq_key_present"],
            "groq_validated": groq_val["groq_validated"],
            "configured": groq_val["groq_key_present"],
            "model": groq_models[0],
            "rotation": groq_models,
            "status": groq_val["status"],
            "error": groq_val.get("error"),
        },
        "gemini": {
            "enabled": bool(p_cfg.get("gemini", {}).get("enabled", True)),
            "key_present": gem_val["key_present"],
            "validated": gem_val["validated"],
            "models": get_provider_models("gemini", cfg),
            "status": gem_val["status"],
            "error": gem_val.get("error"),
            "privacy_locked": True,
        },
        "openrouter": {
            "enabled": bool(p_cfg.get("openrouter", {}).get("enabled", True)),
            "key_present": or_val["key_present"],
            "validated": or_val["validated"],
            "models": get_provider_models("openrouter", cfg),
            "status": or_val["status"],
            "error": or_val.get("error"),
            "privacy_filter": bool(p_cfg.get("openrouter_privacy_filter", True)),
        },
        "ollama": ollama_status,
    }


_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "what", "when", "where", "which", "who",
    "how", "why", "from", "about", "into", "your", "have", "has", "was", "were", "are",
    "can", "could", "would", "should", "will", "just", "please", "tell", "give", "show",
}

_PERSONAL_PRONOUN_RE = re.compile(
    r"\b(my|mine|myself|our|ours|i'm|i've|i'd|i'll|i\s+am|i\s+have|i\s+live|i\s+work|for\s+me)\b",
    re.I,
)
_LOCAL_PATH_OR_FILE_RE = re.compile(
    r"([a-zA-Z]:\\|\.(?:pdf|docx?|xlsx?|csv|txt|md|json|py|png|jpe?g|mp3|wav)\b|"
    r"\b(?:desktop|documents|downloads|clips|resume|cv|folder|file|files|notes?|reminder|reminders|"
    r"screenshot|window|windows|tab|tabs|diagnostic|diagnostics)\b)",
    re.I,
)
_CONTEXT_REF_RE = re.compile(
    r"\b(first\s+one|second\s+one|third\s+one|first\s+\w+|that\s+file|the\s+file|that\s+doc|"
    r"close\s+it|close\s+them|close\s+all|close\s+the\s+tab|open\s+it|edit\s+it|read\s+it)\b",
    re.I,
)
_PII_RE = re.compile(
    r"\b(password|otp|secret|token|aadhaar|pan\s*card|salary|bank\s*account|medical|doctor|"
    r"home\s+address|phone\s+number|email)\b",
    re.I,
)


def classify_request_privacy(
    user_text: str,
    memory: MemoryStore | None = None,
    session_context: SessionContext | None = None,
) -> dict[str, Any]:
    """
    Classify whether a request involves private/personal user context, saved memory, or local files.
    Personal requests are strictly blocked from Gemini free tier (and OpenRouter when filter is enabled).
    """
    cleaned = str(user_text or "").strip()
    reasons: list[str] = []

    if _PERSONAL_PRONOUN_RE.search(cleaned):
        reasons.append("personal_pronoun")
    if _LOCAL_PATH_OR_FILE_RE.search(cleaned):
        reasons.append("local_file_or_system_artifact")
    if _PII_RE.search(cleaned):
        reasons.append("sensitive_pii_keyword")

    # Check active session context for user files/tabs/pending document tasks
    if session_context is not None:
        if session_context.has_pending_question() or session_context.active_document or session_context.last_opened_file:
            if _CONTEXT_REF_RE.search(cleaned) or session_context.has_pending_question():
                reasons.append("active_personal_session_context")
        elif session_context.last_search_kind == "file" and _CONTEXT_REF_RE.search(cleaned):
            reasons.append("file_list_reference")
    elif _CONTEXT_REF_RE.search(cleaned):
        reasons.append("context_reference")

    cfg = load_config()
    address = str(cfg.get("greeting", {}).get("address_style", "sir") or "sir").strip()
    if address and address.lower() != "sir" and re.search(rf"\b{re.escape(address)}\b", cleaned, re.I):
        reasons.append("user_identifier")

    # Check if user query hits any saved fact title or meaningful keywords in SQLite memory
    if memory is not None:
        try:
            facts = memory.list_facts(limit=40)
            q_tokens = {
                w.lower()
                for w in re.findall(r"[a-zA-Z0-9]{4,}", cleaned)
                if w.lower() not in _STOPWORDS
            }
            if q_tokens and facts:
                for fact in facts:
                    title = str(fact.get("title", "")).lower()
                    content = str(fact.get("content", "")).lower()
                    f_tokens = {
                        w.lower()
                        for w in re.findall(r"[a-zA-Z0-9]{4,}", f"{title} {content}")
                        if w.lower() not in _STOPWORDS
                    }
                    if q_tokens & f_tokens:
                        reasons.append(f"matches_fact:{fact.get('title', 'memory')}")
                        break
        except Exception:
            pass
        # Brick 5: explicit memory/routine language, or a clear hit on
        # learned memory, is personal and stays off Gemini/OpenRouter.
        if _MEMORY_CUE_RE.search(cleaned):
            reasons.append("memory_or_routine_request")
        else:
            try:
                if LearningEngine(memory, load_config()).has_relevant_memory(cleaned):
                    reasons.append("matches_learned_memory")
            except Exception:
                pass

    return {
        "is_personal": len(reasons) > 0,
        "reasons": reasons,
    }


def _select_relevant_facts(
    user_text: str,
    facts: list[dict[str, Any]],
    session_context: SessionContext | None = None,
    *,
    allow_single_fallback: bool = True,
) -> list[dict[str, Any]]:
    """Return only facts relevant to the user text or active session entities."""
    if not facts:
        return []
    context_text = ""
    if session_context is not None:
        try:
            context_text = session_context.to_prompt_block()
        except Exception:
            context_text = ""
    tokens = {
        w.lower()
        for w in re.findall(r"[a-zA-Z0-9]{3,}", f"{user_text} {context_text}")
        if w.lower() not in _STOPWORDS
    }
    scored: list[tuple[int, dict[str, Any]]] = []
    for fact in facts:
        title_l = str(fact.get("title", "")).lower()
        body_l = str(fact.get("content", "")).lower()
        t_words = {w for w in re.findall(r"[a-zA-Z0-9]{3,}", title_l) if w not in _STOPWORDS}
        b_words = {w for w in re.findall(r"[a-zA-Z0-9]{3,}", body_l) if w not in _STOPWORDS}
        score = len(tokens & t_words) * 3 + len(tokens & b_words)
        if score > 0:
            scored.append((score, fact))
    if scored:
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item[1] for item in scored[:5]]
    if allow_single_fallback and len(facts) == 1:
        return facts[:1]
    return []


def _prompt_likely_needs_tools(user_text: str, session_context: SessionContext | None = None) -> bool:
    """Heuristic detecting prompts that probably need local tools rather than pure chat."""
    cleaned = str(user_text or "").strip().lower()
    if session_context is not None and session_context.has_pending_question():
        return True
    if _CONTEXT_REF_RE.search(cleaned):
        return True
    tool_cues = (
        r"\b(open|close|launch|start|quit|exit|focus|switch\s+to|find|search|look\s+up|browse|"
        r"read|create|write|edit|append|screenshot|volume|mute|unmute|remind|note|type|press|"
        r"lock\s+pc|weather|forecast|temperature|rain|news|headlines|capabilities|what\s+can\s+you\s+do|"
        r"limitations|diagnostics|windows|tabs?|resume|pdf|docx|file|folder|website|url)\b"
    )
    return bool(re.search(tool_cues, cleaned, re.I))


def _build_conversation_messages(
    user_text: str,
    memory: MemoryStore,
    session_context: SessionContext | None = None,
    *,
    include_facts: bool = True,
    allow_single_fallback: bool = True,
    include_context: bool = True,
    personality_mode: str | None = None,
    personality_meta: dict[str, Any] | None = None,
    address_style: str | None = None,
    has_tool_error: bool = False,
    public_history_sanitized: bool = False,
) -> list[dict[str, Any]]:
    """
    Keep static cache-friendly system prompt first, followed by relevant facts (when private),
    session context (when private), active personality directive, and trimmed last 10 turns.
    """
    messages: list[dict[str, Any]] = [{"role": "system", "content": build_system_prompt()}]

    if include_facts:
        # Brick 5: relevant learned memory (capped, marked personal). This
        # branch only runs for the private message set; public messages are
        # built with include_facts=False, so memory never reaches
        # Gemini/OpenRouter.
        memory_block = ""
        try:
            # Relevance-only injection (Brick 5): no single-fact fallback,
            # so unrelated prompts carry zero personal memory.
            memory_block = LearningEngine(memory, load_config()).recall_for_prompt(user_text)
        except Exception:
            memory_block = ""
        if memory_block:
            messages.append({"role": "system", "content": memory_block})
        else:
            all_facts = memory.list_facts(limit=24)
            relevant = _select_relevant_facts(
                user_text,
                all_facts,
                session_context=session_context if include_context else None,
                allow_single_fallback=allow_single_fallback,
            )
            if relevant:
                facts_lines = [f"- {f['title']}: {str(f['content'])[:120]}" for f in relevant]
                messages.append(
                    {
                        "role": "system",
                        "content": "Saved notes/facts:\n" + "\n".join(facts_lines),
                    }
                )

    if include_context and session_context is not None:
        ctx_block = session_context.to_prompt_block()
        if ctx_block:
            messages.append(
                {
                    "role": "system",
                    "content": "Current session context (for resolving references and pending questions):\n" + ctx_block,
                }
            )

    if personality_mode and personality_meta:
        cfg = load_config()
        addr = address_style or cfg.get("greeting", {}).get("address_style", "sir") or "sir"
        messages.append(
            {
                "role": "system",
                "content": build_mode_directive(
                    personality_mode,
                    personality_meta,
                    addr,
                    has_tool_error=has_tool_error,
                ),
            }
        )

    recent = memory.get_recent_messages(limit=MAX_HISTORY_TURNS)
    if public_history_sanitized:
        # Strip prior turns containing personal references or local file artifacts before calling Gemini/OpenRouter
        safe_recent: list[dict[str, Any]] = []
        for msg in recent[-4:]:
            txt = str(msg.get("content", ""))
            if _PERSONAL_PRONOUN_RE.search(txt) or _LOCAL_PATH_OR_FILE_RE.search(txt):
                continue
            safe_recent.append(msg)
        recent = safe_recent

    for msg in recent:
        role = msg.get("role", "user")
        if role in ("user", "assistant"):
            content = str(msg.get("content", "")).strip()
            if content:
                messages.append({"role": role, "content": content[:260]})

    if not recent or recent[-1].get("role") != "user" or recent[-1].get("content") != user_text:
        messages.append({"role": "user", "content": user_text})
    return messages


def _compact_tool_result_for_llm(tool_name: str, tool_res: dict[str, Any]) -> str:
    """Keep tool outputs token-economic while preserving key facts, links, and sources."""
    compact: dict[str, Any] = {
        "ok": bool(tool_res.get("ok")),
        "verified": bool(tool_res.get("verified")),
        "message": str(tool_res.get("message", ""))[:650],
    }
    for flag in ("needs_slot", "needs_confirmation", "needs_force_confirmation"):
        if tool_res.get(flag):
            compact[flag] = tool_res[flag]

    raw_data = tool_res.get("data")
    if isinstance(raw_data, dict):
        data = {k: v for k, v in raw_data.items() if k not in ("spoken_summary", "chunks")}
        if tool_name in ("web_search", "get_news"):
            key = "results" if "results" in data else "headlines"
            if isinstance(data.get(key), list):
                cap = 5
                trimmed_items = []
                for it in data[key][:cap]:
                    if not isinstance(it, dict):
                        continue
                    item_copy = {k: v for k, v in it.items() if v not in (None, "")}
                    for txt_k in ("snippet", "summary"):
                        if isinstance(item_copy.get(txt_k), str):
                            item_copy[txt_k] = item_copy[txt_k][:110]
                    if isinstance(item_copy.get("url"), str) and len(item_copy["url"]) > 90:
                        item_copy["url"] = item_copy["url"][:80] + "..."
                    trimmed_items.append(item_copy)
                data[key] = trimmed_items
        elif tool_name == "find_files" and isinstance(data.get("matches"), list):
            data["matches"] = data["matches"][:10]
        elif tool_name == "list_open_windows" and isinstance(data.get("windows"), list):
            data["windows"] = data["windows"][:10]
        elif tool_name == "read_document":
            if isinstance(data.get("excerpt"), str):
                data["excerpt"] = data["excerpt"][:1200]
            if isinstance(data.get("chunk_text"), str):
                data["chunk_text"] = data["chunk_text"][:800]
        elif tool_name == "fetch_url" and isinstance(data.get("content"), str):
            data["content"] = data["content"][:2000]
        compact["data"] = data

    serialized = json.dumps(compact, ensure_ascii=False)
    limit = 2600 if tool_name == "fetch_url" else 1850
    if len(serialized) > limit:
        if isinstance(compact.get("data"), dict):
            for k in ("content", "excerpt"):
                if isinstance(compact["data"].get(k), str):
                    compact["data"][k] = compact["data"][k][:1900 if tool_name == "fetch_url" else 750]
            serialized = json.dumps(compact, ensure_ascii=False)
    return serialized


def _is_rate_limit_exception(exc: Exception) -> tuple[bool, Mapping[str, Any] | None]:
    if isinstance(exc, RateLimitError):
        resp = getattr(exc, "response", None)
        return True, getattr(resp, "headers", None)
    status_code = getattr(exc, "status_code", None)
    if status_code in (429, 413) or (status_code == 413 and "rate_limit" in str(exc).lower()):
        resp = getattr(exc, "response", None)
        return True, getattr(resp, "headers", None)
    if "429" in str(exc) or "rate_limit" in str(exc).lower():
        resp = getattr(exc, "response", None)
        return True, getattr(resp, "headers", None)
    return False, None


def _call_groq_sync(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    model_name: str,
    api_key: str,
) -> dict[str, Any]:
    client = Groq(api_key=api_key, timeout=20.0, max_retries=0)
    kwargs: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "temperature": 0.35,
        "max_tokens": 600,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
        kwargs["parallel_tool_calls"] = True
    raw_resp = client.chat.completions.with_raw_response.create(**kwargs)
    headers = getattr(raw_resp, "headers", None)
    completion = raw_resp.parse()
    choice = completion.choices[0].message
    usage = getattr(completion, "usage", None)
    total_tokens = int(getattr(usage, "total_tokens", 0) or 0)

    tool_calls_out: list[dict[str, Any]] = []
    for tc in getattr(choice, "tool_calls", None) or []:
        tool_calls_out.append(
            {
                "id": tc.id or f"call_{uuid.uuid4().hex[:8]}",
                "name": tc.function.name,
                "arguments_raw": tc.function.arguments or "{}",
            }
        )
    return {
        "content": choice.content or "",
        "tool_calls": tool_calls_out,
        "headers": dict(headers) if headers else {},
        "total_tokens": total_tokens,
    }


def _call_openai_compat_sync(
    provider_name: str,
    base_url: str,
    api_key: str,
    model_name: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    max_tokens: int = 750,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Call OpenAI-compatible HTTP endpoint (Gemini Flash AI Studio / OpenRouter) synchronously."""
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    payload: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "temperature": 0.35,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    with httpx.Client(timeout=24.0) as client:
        resp = client.post(url, headers=headers, json=payload)

    if resp.status_code != 200:
        err_text = resp.text[:320]
        try:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("error"), dict):
                err_text = str(body["error"].get("message") or err_text)
        except Exception:
            pass
        exc = httpx.HTTPStatusError(
            f"{provider_name} HTTP {resp.status_code}: {err_text}",
            request=resp.request,
            response=resp,
        )
        setattr(exc, "status_code", resp.status_code)
        setattr(exc, "is_tool_schema_error", resp.status_code == 400 and "tool" in err_text.lower())
        raise exc

    data = resp.json()
    choices = data.get("choices") or []
    msg = choices[0].get("message", {}) if choices else {}
    usage = data.get("usage") or {}
    total_tokens = int(usage.get("total_tokens", 0) or 0)

    tool_calls_out: list[dict[str, Any]] = []
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        raw_args = fn.get("arguments", "{}")
        tc_entry: dict[str, Any] = {
            "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
            "name": str(fn.get("name") or ""),
            "arguments_raw": raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
        }
        if tc.get("extra_content"):
            tc_entry["extra_content"] = tc["extra_content"]
        tool_calls_out.append(tc_entry)

    return {
        "content": msg.get("content") or "",
        "tool_calls": tool_calls_out,
        "headers": dict(resp.headers),
        "total_tokens": total_tokens,
    }


async def _call_ollama(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    models_cfg: dict[str, Any],
) -> dict[str, Any]:
    url = str(models_cfg.get("ollama_url", "http://localhost:11434")).rstrip("/")
    payload: dict[str, Any] = {
        "model": models_cfg.get("ollama_model", "phi4-mini"),
        "messages": messages,
        "stream": False,
        "keep_alive": models_cfg.get("ollama_keep_alive", "2m"),
        "options": {"num_ctx": int(models_cfg.get("ollama_num_ctx", 2048))},
    }
    if tools:
        payload["tools"] = tools
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(f"{url}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()

    msg = data.get("message", {})
    tool_calls_out: list[dict[str, Any]] = []
    for tc in msg.get("tool_calls") or []:
        fn = tc.get("function", {})
        raw_args = fn.get("arguments", {})
        tool_calls_out.append(
            {
                "id": f"ollama_{uuid.uuid4().hex[:8]}",
                "name": fn.get("name", ""),
                "arguments_raw": raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
            }
        )
    return {
        "content": msg.get("content", "") or "",
        "tool_calls": tool_calls_out,
    }


def _parse_tool_args(raw: Any) -> tuple[bool, dict[str, Any], str]:
    if isinstance(raw, dict):
        return True, raw, ""
    try:
        parsed = json.loads(str(raw or "{}"))
        if isinstance(parsed, dict):
            return True, parsed, ""
        return False, {}, "Tool arguments JSON did not decode to an object."
    except json.JSONDecodeError as exc:
        return False, {}, f"Malformed tool arguments JSON: {exc}"


def _pick_available_groq_model(
    groq_models: list[str],
    preferred: str | None = None,
    *,
    require_tools: bool = False,
) -> str | None:
    if preferred and preferred in groq_models:
        if not rate_limits.is_cooling_down(preferred) and (
            not require_tools or not rate_limits.is_chat_only(_usage_key("groq", preferred))
        ):
            return preferred
    for m in groq_models:
        if rate_limits.is_cooling_down(m):
            continue
        if require_tools and rate_limits.is_chat_only(_usage_key("groq", m)):
            continue
        return m
    return None


def _pick_available_provider_model(
    provider: str,
    models: list[str],
    *,
    require_tools: bool = False,
) -> str | None:
    for m in models:
        ukey = _usage_key(provider, m)
        if rate_limits.is_cooling_down(ukey):
            continue
        if require_tools and rate_limits.is_chat_only(ukey):
            continue
        return m
    return None


async def _call_groq_with_rotation(
    messages: list[dict[str, Any]],
    tools_schema: list[dict[str, Any]],
    groq_models: list[str],
    api_key: str,
    memory: MemoryStore,
    retries_remaining: int,
    preferred_model: str | None = None,
    require_tools: bool = False,
) -> tuple[dict[str, Any] | None, str | None, bool, int, str | None]:
    """
    Attempt Groq with ordered rotation on 429/413 and at most one retry per request.
    Returns (response, model_used, hit_rate_limit, retries_remaining, error_msg).
    """
    model_name = _pick_available_groq_model(groq_models, preferred_model, require_tools=require_tools)
    if not model_name:
        short_wait = rate_limits.get_shortest_tpm_wait_sec(groq_models)
        if short_wait is not None and 0 < short_wait <= 48.0:
            await asyncio.sleep(short_wait + 0.5)
            model_name = _pick_available_groq_model(groq_models, preferred_model, require_tools=require_tools)
    if not model_name:
        return None, None, True, retries_remaining, "All Groq models are cooling down or chat-only."

    hit_429 = False
    tpm_waits = 0
    last_error: str | None = None

    while model_name:
        memory.increment_api_usage(model_name, requests=1, tokens=0)
        try:
            res = await asyncio.to_thread(
                _call_groq_sync,
                messages,
                tools_schema,
                model_name,
                api_key,
            )
            rate_limits.record_headers(model_name, res.get("headers"))
            toks = int(res.get("total_tokens", 0) or 0)
            if toks > 0:
                memory.increment_api_usage(model_name, requests=0, tokens=toks)
            return res, model_name, hit_429, retries_remaining, None
        except Exception as exc:
            if isinstance(exc, AuthenticationError) or getattr(exc, "status_code", None) == 401:
                mark_groq_auth_invalid(str(exc))
            is_429, err_headers = _is_rate_limit_exception(exc)
            last_error = str(exc)
            if is_429:
                hit_429 = True
                retry_after = rate_limits.parse_retry_after(err_headers, default_sec=60.0, exc_text=last_error)
                rem_req_hdr = None
                if err_headers:
                    rem_req_hdr = rate_limits._parse_int(
                        {str(k).lower(): v for k, v in err_headers.items()}.get("x-ratelimit-remaining-requests")
                    )
                low_err = last_error.lower()
                is_tpm_only = (
                    (getattr(exc, "status_code", None) == 413 or "tokens per minute" in low_err or " tpm" in low_err)
                    and "requests per day" not in low_err
                    and rem_req_hdr != 0
                )
                until = rate_limits.mark_cooldown(model_name, retry_after, err_headers, is_tpm_only=is_tpm_only)
                memory.log_action(
                    "groq_rate_limit",
                    {"model": model_name, "retry_after_sec": retry_after, "tpm_only": is_tpm_only},
                    {"status": 429, "cooldown_until": until},
                    success=False,
                    source="llm",
                )
                if retries_remaining > 0:
                    retries_remaining -= 1
                    next_model = _pick_available_groq_model(groq_models, require_tools=require_tools)
                    if next_model and next_model != model_name:
                        model_name = next_model
                        continue
                if tpm_waits < 2 and is_tpm_only and retry_after <= 45.0:
                    tpm_waits += 1
                    await asyncio.sleep(retry_after + 0.5)
                    continue
            return None, None, hit_429, retries_remaining, last_error

    return None, None, hit_429, retries_remaining, last_error


async def _call_openai_compat_with_rotation(
    provider_name: str,
    base_url: str,
    api_key: str,
    models: list[str],
    messages: list[dict[str, Any]],
    tools_schema: list[dict[str, Any]],
    memory: MemoryStore,
    retries_remaining: int,
    *,
    require_tools: bool = False,
    extra_headers: dict[str, str] | None = None,
) -> tuple[dict[str, Any] | None, str | None, bool, int, str | None]:
    """Attempt Gemini or OpenRouter models with 429/413/401/tool-schema quarantine handling."""
    model_name = _pick_available_provider_model(provider_name, models, require_tools=require_tools)
    if not model_name:
        return None, None, True, retries_remaining, f"All {provider_name} models are cooling down or chat-only."

    hit_429 = False
    last_error: str | None = None
    attempts = 0
    max_attempts = min(len(models), 2 if retries_remaining > 0 else 1)

    while model_name and attempts < max_attempts:
        attempts += 1
        ukey = _usage_key(provider_name, model_name)
        memory.increment_api_usage(ukey, requests=1, tokens=0)
        try:
            res = await asyncio.to_thread(
                _call_openai_compat_sync,
                provider_name,
                base_url,
                api_key,
                model_name,
                messages,
                tools_schema,
                max_tokens=800 if provider_name == "gemini" else 600,
                extra_headers=extra_headers,
            )
            rate_limits.record_headers(ukey, res.get("headers"))
            toks = int(res.get("total_tokens", 0) or 0)
            if toks > 0:
                memory.increment_api_usage(ukey, requests=0, tokens=toks)
            _record_provider_runtime_status(provider_name, key_present=True, validated=True, status="ready", error=None)
            return res, model_name, hit_429, retries_remaining, None
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            last_error = str(exc)
            if status_code in (401, 403):
                _record_provider_runtime_status(
                    provider_name,
                    key_present=True,
                    validated=False,
                    status="invalid_api_key",
                    error=last_error,
                )
                return None, None, hit_429, retries_remaining, last_error

            if getattr(exc, "is_tool_schema_error", False) or (status_code == 400 and tools_schema):
                marked = rate_limits.record_tool_failure(ukey, last_error)
                if marked:
                    memory.log_action(
                        "provider_marked_chat_only",
                        {"provider": provider_name, "model": model_name, "reason": last_error[:140]},
                        {"chat_only": True},
                        success=False,
                        source="llm",
                    )

            is_429, err_headers = _is_rate_limit_exception(exc)
            if is_429:
                hit_429 = True
                retry_after = rate_limits.parse_retry_after(err_headers, default_sec=60.0, exc_text=last_error)
                until = rate_limits.mark_cooldown(ukey, retry_after, err_headers, is_tpm_only=(status_code == 413))
                memory.log_action(
                    f"{provider_name}_rate_limit",
                    {"model": model_name, "retry_after_sec": retry_after},
                    {"status": status_code or 429, "cooldown_until": until},
                    success=False,
                    source="llm",
                )

            if retries_remaining > 0 or status_code in (404, 503, 400):
                if is_429 and retries_remaining > 0:
                    retries_remaining -= 1
                next_model = _pick_available_provider_model(provider_name, models, require_tools=require_tools)
                if next_model and next_model != model_name:
                    model_name = next_model
                    continue
            return None, None, hit_429, retries_remaining, last_error

    return None, None, hit_429, retries_remaining, last_error


async def test_provider_connection(provider_name: str, memory: MemoryStore) -> dict[str, Any]:
    """Run one minimal live probe call from Settings UI and return latency + headers."""
    cfg = load_config()
    p_name = provider_name.strip().lower()
    p_cfg = cfg.get("providers", {}).get(p_name, {})
    t0 = time.perf_counter()

    if p_name == "groq":
        key = get_groq_api_key()
        models = get_groq_rotation_models(cfg)
        if not key:
            return {"ok": False, "provider": "groq", "error": "GROQ_API_KEY missing in .env"}
        model = models[0]
        memory.increment_api_usage(model, requests=1, tokens=0)
        try:
            res = await asyncio.to_thread(
                _call_groq_sync,
                [{"role": "user", "content": "Reply with OK only."}],
                [],
                model,
                key,
            )
            ms = int(round((time.perf_counter() - t0) * 1000))
            rate_limits.record_headers(model, res.get("headers"))
            toks = int(res.get("total_tokens", 0) or 0)
            if toks > 0:
                memory.increment_api_usage(model, requests=0, tokens=toks)
            st = rate_limits.get_model_state(model)
            return {
                "ok": True,
                "provider": "groq",
                "model": model,
                "latency_ms": ms,
                "reply": format_spoken_reply(res.get("content", ""))[:120],
                "remaining_requests": st.get("remaining_requests"),
                "remaining_tokens": st.get("remaining_tokens"),
                "tokens": toks,
            }
        except Exception as exc:
            return {"ok": False, "provider": "groq", "model": model, "error": str(exc)}

    if p_name in ("gemini", "openrouter"):
        key = get_gemini_api_key() if p_name == "gemini" else get_openrouter_api_key()
        if not key:
            env_name = "GEMINI_API_KEY" if p_name == "gemini" else "OPENROUTER_API_KEY"
            return {"ok": False, "provider": p_name, "error": f"{env_name} missing in .env"}
        models = get_provider_models(p_name, cfg)
        model = models[0]
        base_url = str(
            p_cfg.get(
                "base_url",
                "https://generativelanguage.googleapis.com/v1beta/openai" if p_name == "gemini" else "https://openrouter.ai/api/v1",
            )
        )
        extra_hdrs = {"HTTP-Referer": "http://127.0.0.1:8765", "X-Title": "JET Assistant"} if p_name == "openrouter" else None
        ukey = _usage_key(p_name, model)
        memory.increment_api_usage(ukey, requests=1, tokens=0)
        try:
            res = await asyncio.to_thread(
                _call_openai_compat_sync,
                p_name,
                base_url,
                key,
                model,
                [{"role": "user", "content": "Reply with OK only."}],
                [],
                max_tokens=32,
                extra_headers=extra_hdrs,
            )
            ms = int(round((time.perf_counter() - t0) * 1000))
            rate_limits.record_headers(ukey, res.get("headers"))
            toks = int(res.get("total_tokens", 0) or 0)
            if toks > 0:
                memory.increment_api_usage(ukey, requests=0, tokens=toks)
            _record_provider_runtime_status(p_name, key_present=True, validated=True, status="ready", error=None)
            st = rate_limits.get_model_state(ukey)
            return {
                "ok": True,
                "provider": p_name,
                "model": model,
                "latency_ms": ms,
                "reply": format_spoken_reply(res.get("content", ""))[:120],
                "remaining_requests": st.get("remaining_requests"),
                "remaining_tokens": st.get("remaining_tokens"),
                "tokens": toks,
            }
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            if status_code in (401, 403):
                _record_provider_runtime_status(
                    p_name, key_present=True, validated=False, status="invalid_api_key", error=str(exc)
                )
            return {"ok": False, "provider": p_name, "model": model, "error": str(exc)}

    if p_name == "ollama":
        try:
            res = await _call_ollama(
                [{"role": "user", "content": "Reply with OK only."}],
                [],
                cfg.get("models", {}),
            )
            ms = int(round((time.perf_counter() - t0) * 1000))
            return {
                "ok": True,
                "provider": "ollama",
                "model": cfg.get("models", {}).get("ollama_model", "phi4-mini"),
                "latency_ms": ms,
                "reply": format_spoken_reply(res.get("content", ""))[:120],
            }
        except Exception as exc:
            return {"ok": False, "provider": "ollama", "error": str(exc)}

    return {"ok": False, "provider": p_name, "error": "Unsupported provider."}


def _ordered_providers_for_request(
    cfg: dict[str, Any],
    memory: MemoryStore,
    *,
    is_personal: bool,
    needs_tools: bool,
) -> list[str]:
    """Compute ordered eligible providers honoring privacy gates and 80% daily budget guard."""
    p_cfg = cfg.get("providers", {})
    raw_order = [str(p).strip().lower() for p in p_cfg.get("order", ["groq", "gemini", "openrouter", "ollama"])]
    snap = get_budget_snapshot(memory)
    threshold = float(p_cfg.get("budget_guard_threshold", 0.80))

    eligible: list[str] = []
    for pname in raw_order:
        if pname not in ("groq", "gemini", "openrouter", "ollama"):
            continue
        sub = p_cfg.get(pname, {})
        if not bool(sub.get("enabled", True)):
            continue
        # Gemini privacy rule is always strictly enforced when privacy_filter is active (default locked True)
        # Brick 5 hard rule: personal requests (incl. learned memory) never
        # go to Gemini/OpenRouter, whatever the privacy toggles say.
        if pname in ("gemini", "openrouter") and is_personal:
            continue
        eligible.append(pname)

    # Budget guard: when Groq is at >=80% daily budget, offload non-personal pure chat so Groq stays reserved for tools & private prompts
    groq_pct = float(snap.get("providers", {}).get("groq", {}).get("pct", 0.0))
    if "groq" in eligible and groq_pct >= threshold and not is_personal and not needs_tools:
        public_alternatives = [p for p in eligible if p in ("gemini", "openrouter")]
        has_live_alt = any(
            (p == "gemini" and bool(get_gemini_api_key()))
            or (p == "openrouter" and bool(get_openrouter_api_key()))
            for p in public_alternatives
        )
        if has_live_alt:
            reordered = [p for p in eligible if p != "groq"] + ["groq"]
            eligible = reordered

    return eligible


async def run_brain(
    user_text: str,
    memory: MemoryStore,
    cancel_event: asyncio.Event,
    emit_event: EmitFn,
    request_confirmation: ConfirmFn,
    session_context: SessionContext | None = None,
) -> dict[str, Any]:
    """Run multi-provider LLM reasoning with privacy routing, personality modes, 429 cooldowns, and max 8 tool steps."""
    bind_session_context(session_context)
    cfg = load_config()
    models_cfg = cfg.get("models", {})
    p_cfg = cfg.get("providers", {})
    address_style = str(cfg.get("greeting", {}).get("address_style", "sir") or "sir")

    # Track explicit humour feedback in persistent memory
    fb = detect_humour_feedback(user_text)
    if fb:
        record_humour_feedback(memory, fb, reason=user_text[:80])

    privacy = classify_request_privacy(user_text, memory, session_context=session_context)
    is_personal = bool(privacy["is_personal"])
    needs_tools = _prompt_likely_needs_tools(user_text, session_context=session_context)

    mode, mode_meta = select_effective_mode(
        user_text,
        cfg,
        memory=memory,
        session_context=session_context,
    )
    # V3.1 diagnosis: log per-turn personality decision so humour can be tuned.
    try:
        memory.log_action(
            "personality_turn",
            {"text": user_text[:120]},
            {"mode": mode, "allow_joke": bool(mode_meta.get("allow_joke")),
             "humour": mode_meta.get("humour"), "casual": mode_meta.get("casual"),
             "exchanges_since_joke": mode_meta.get("exchanges_since_joke"),
             "required_joke_gap": mode_meta.get("required_joke_gap"),
             "cooldown_multiplier": mode_meta.get("cooldown_multiplier"),
             "mode_source": mode_meta.get("mode_source")},
            success=True, source="personality",
        )
    except Exception:
        pass

    tools_schema_nullable = get_llm_tool_schemas(nullable_optional=True)
    tools_schema_plain = get_llm_tool_schemas(nullable_optional=False)

    # Maintain unified private vs privacy-sanitized message histories; append tool steps symmetrically
    private_messages = _build_conversation_messages(
        user_text,
        memory,
        session_context=session_context,
        include_facts=True,
        allow_single_fallback=True,
        include_context=True,
        personality_mode=mode,
        personality_meta=mode_meta,
        address_style=address_style,
    )
    public_messages = _build_conversation_messages(
        user_text,
        memory,
        session_context=None,
        include_facts=False,
        allow_single_fallback=False,
        include_context=False,
        personality_mode=mode,
        personality_meta=mode_meta,
        address_style=address_style,
        public_history_sanitized=True,
    )

    provider_used = "none"
    active_groq_model: str | None = None
    last_errors: dict[str, str] = {}
    saw_429 = False
    retries_remaining = MAX_429_RETRIES_PER_REQUEST
    tool_steps = 0
    executed_tools: list[str] = []
    tool_outcomes: list[str] = []
    session_tainted_personal = is_personal
    has_tool_error = False

    for _step_idx in range(MAX_TOOL_STEPS + 1):
        if cancel_event.is_set():
            return {"ok": False, "cancelled": True, "reply": "Task stopped.", "provider": provider_used, "steps": tool_steps}

        await emit_event({"type": "state", "state": "thinking", "step": "Reasoning..."})

        candidates = _ordered_providers_for_request(
            cfg,
            memory,
            is_personal=session_tainted_personal,
            needs_tools=(needs_tools or _step_idx > 0),
        )
        response: dict[str, Any] | None = None
        selected_provider = ""
        selected_model = ""
        require_tools_flag = needs_tools or _step_idx > 0

        for pname in candidates:
            if pname == "groq":
                groq_key = get_groq_api_key()
                if not groq_key:
                    last_errors["groq"] = "missing GROQ_API_KEY"
                    continue
                groq_models = get_groq_rotation_models(cfg)
                (
                    g_resp,
                    g_model,
                    hit_429,
                    retries_remaining,
                    g_err,
                ) = await _call_groq_with_rotation(
                    messages=private_messages,
                    tools_schema=tools_schema_nullable,
                    groq_models=groq_models,
                    api_key=groq_key,
                    memory=memory,
                    retries_remaining=retries_remaining,
                    preferred_model=active_groq_model,
                    require_tools=require_tools_flag,
                )
                if hit_429:
                    saw_429 = True
                if g_resp is not None and g_model:
                    response = g_resp
                    active_groq_model = g_model
                    selected_provider = "groq"
                    selected_model = g_model
                    provider_used = f"groq:{g_model}"
                    break
                if g_err:
                    last_errors["groq"] = g_err

            elif pname in ("gemini", "openrouter"):
                key = get_gemini_api_key() if pname == "gemini" else get_openrouter_api_key()
                if not key:
                    last_errors[pname] = f"missing {'GEMINI_API_KEY' if pname == 'gemini' else 'OPENROUTER_API_KEY'}"
                    continue
                sub_cfg = p_cfg.get(pname, {})
                models = get_provider_models(pname, cfg)
                base_url = str(
                    sub_cfg.get(
                        "base_url",
                        "https://generativelanguage.googleapis.com/v1beta/openai" if pname == "gemini" else "https://openrouter.ai/api/v1",
                    )
                )
                extra_hdrs = {"HTTP-Referer": "http://127.0.0.1:8765", "X-Title": "JET Assistant"} if pname == "openrouter" else None
                # Gemini/OpenRouter only ever see the sanitized public set.
                req_msgs = public_messages
                o_resp, o_model, hit_429, retries_remaining, o_err = await _call_openai_compat_with_rotation(
                    provider_name=pname,
                    base_url=base_url,
                    api_key=key,
                    models=models,
                    messages=req_msgs,
                    tools_schema=tools_schema_plain,
                    memory=memory,
                    retries_remaining=retries_remaining,
                    require_tools=require_tools_flag,
                    extra_headers=extra_hdrs,
                )
                if hit_429:
                    saw_429 = True
                if o_resp is not None and o_model:
                    response = o_resp
                    selected_provider = pname
                    selected_model = o_model
                    provider_used = f"{pname}:{o_model}"
                    break
                if o_err:
                    last_errors[pname] = o_err

            elif pname == "ollama":
                try:
                    ol_resp = await _call_ollama(private_messages, tools_schema_nullable, models_cfg)
                    ol_model = str(models_cfg.get("ollama_model", "phi4-mini"))
                    memory.increment_api_usage(_usage_key("ollama", ol_model), requests=1, tokens=0)
                    response = ol_resp
                    selected_provider = "ollama"
                    selected_model = ol_model
                    provider_used = f"ollama:{ol_model}"
                    break
                except Exception as exc:
                    last_errors["ollama"] = str(exc)

        if response is None:
            if saw_429:
                return {
                    "ok": False,
                    "cancelled": False,
                    "exhausted": True,
                    "reply": "Sir, cloud allowance is exhausted for today, local commands still work",
                    "provider": "none",
                    "steps": tool_steps,
                    "mode": mode,
                    "is_personal": session_tainted_personal,
                }
            detail = "; ".join(f"{k}: {v}" for k, v in last_errors.items()) or "no configured provider succeeded"
            return {
                "ok": False,
                "cancelled": False,
                "reply": f"Unable to reach any configured AI brain ({detail}). Local commands still work, {address_style}.",
                "provider": "none",
                "steps": tool_steps,
                "mode": mode,
                "is_personal": session_tainted_personal,
            }

        if cancel_event.is_set():
            return {"ok": False, "cancelled": True, "reply": "Task stopped.", "provider": provider_used, "steps": tool_steps}

        tool_calls = response.get("tool_calls") or []
        if not tool_calls:
            raw_reply = str(response.get("content", "")).strip()
            formatted = format_spoken_reply(raw_reply)
            if not formatted or formatted.lower().strip(".!") == "done":
                if tool_outcomes:
                    reply_text = format_spoken_reply(" ".join(tool_outcomes[-3:]))
                else:
                    reply_text = f"I'm ready, {address_style} — please let me know specifically what you'd like me to check or do."
            else:
                reply_text = formatted

            # Record turn humour pacing cleanly
            if mode == "friday" and mode_meta.get("allow_joke") and not has_tool_error:
                record_humour_feedback(memory, "joke_told", reason=f"mode={mode}")
            else:
                record_humour_feedback(memory, "normal_turn")

            memory.log_action(
                "multi_provider_route",
                {
                    "mode": mode,
                    "is_personal": session_tainted_personal,
                    "privacy_reasons": privacy["reasons"][:4],
                },
                {"provider": selected_provider, "model": selected_model, "route": provider_used, "steps": tool_steps},
                success=True,
                source="llm",
            )
            if session_context is not None:
                session_context.update_from_turn(user_text, reply_text, tools_called=executed_tools)
            return {
                "ok": True,
                "cancelled": False,
                "reply": reply_text,
                "provider": provider_used,
                "steps": tool_steps,
                "mode": mode,
                "is_personal": session_tainted_personal,
            }

        assistant_tool_calls: list[dict[str, Any]] = []
        for tc in tool_calls:
            entry_tc: dict[str, Any] = {
                "id": tc["id"],
                "type": "function",
                "function": {"name": tc["name"], "arguments": tc["arguments_raw"]},
            }
            if tc.get("extra_content"):
                entry_tc["extra_content"] = tc["extra_content"]
            assistant_tool_calls.append(entry_tc)

        assistant_msg: dict[str, Any] = {
            "role": "assistant",
            "content": response.get("content") or "",
            "tool_calls": assistant_tool_calls,
        }
        private_messages.append(assistant_msg)
        if any(str(tc.get("name", "")) in _PRIVACY_TOOL_NAMES for tc in tool_calls):
            session_tainted_personal = True
        if not session_tainted_personal:
            public_messages.append(dict(assistant_msg))

        ukey_active = _usage_key(selected_provider, selected_model)

        for tc in tool_calls:
            if cancel_event.is_set():
                return {"ok": False, "cancelled": True, "reply": "Task stopped.", "provider": provider_used, "steps": tool_steps}

            if tool_steps >= MAX_TOOL_STEPS:
                return {
                    "ok": True,
                    "cancelled": False,
                    "reply": f"Stopped after reaching the {MAX_TOOL_STEPS}-step safety limit. Please review completed steps in the action log.",
                    "provider": provider_used,
                    "steps": tool_steps,
                    "mode": mode,
                    "is_personal": session_tainted_personal,
                }

            tool_steps += 1
            tool_name = str(tc.get("name", ""))
            ok_json, args_dict, parse_err = _parse_tool_args(tc.get("arguments_raw"))

            if tool_name in _PRIVACY_TOOL_NAMES:
                session_tainted_personal = True

            await emit_event(
                {
                    "type": "step",
                    "step_num": tool_steps,
                    "max_steps": MAX_TOOL_STEPS,
                    "tool": tool_name,
                    "status": "running",
                    "detail": f"Step {tool_steps}/{MAX_TOOL_STEPS}: {tool_name}",
                }
            )
            await emit_event(
                {
                    "type": "state",
                    "state": "executing",
                    "step": f"{tool_name} ({tool_steps}/{MAX_TOOL_STEPS})",
                    "progress": tool_steps / MAX_TOOL_STEPS,
                }
            )

            if not ok_json:
                tool_res = {"ok": False, "verified": False, "message": parse_err}
                memory.log_action(tool_name, tc.get("arguments_raw"), tool_res, success=False, source="llm")
                has_tool_error = True
                if rate_limits.record_tool_failure(ukey_active, parse_err):
                    memory.log_action(
                        "provider_marked_chat_only",
                        {"provider": selected_provider, "model": selected_model, "reason": parse_err},
                        {"chat_only": True},
                        success=False,
                        source="llm",
                    )
            else:
                spec = get_tool_spec(tool_name)
                if spec is None:
                    tool_res = {
                        "ok": False,
                        "verified": False,
                        "message": f"Tool '{tool_name}' is not in the whitelist.",
                    }
                    memory.log_action(tool_name, args_dict, tool_res, success=False, source="llm")
                    has_tool_error = True
                    if rate_limits.record_tool_failure(ukey_active, f"non_whitelisted:{tool_name}"):
                        memory.log_action(
                            "provider_marked_chat_only",
                            {"provider": selected_provider, "model": selected_model, "reason": f"unknown tool {tool_name}"},
                            {"chat_only": True},
                            success=False,
                            source="llm",
                        )
                else:
                    rate_limits.reset_tool_failures(ukey_active)
                    if spec.confirm_required:
                        approved = await request_confirmation(tool_name, args_dict)
                        if cancel_event.is_set():
                            return {
                                "ok": False,
                                "cancelled": True,
                                "reply": "Task stopped.",
                                "provider": provider_used,
                                "steps": tool_steps,
                            }
                        if not approved:
                            tool_res = {
                                "ok": False,
                                "verified": True,
                                "message": f"User declined confirmation for {tool_name}.",
                            }
                            memory.log_action(tool_name, args_dict, tool_res, success=False, source="llm")
                        else:
                            tool_res = await asyncio.to_thread(execute_tool, tool_name, args_dict, memory, "llm")
                    else:
                        tool_res = await asyncio.to_thread(execute_tool, tool_name, args_dict, memory, "llm")
                        if not tool_res.get("ok") and tool_res.get("needs_confirmation") and tool_name in ("close_app", "close_window", "read_screen", "describe_screen"):
                            approved = await request_confirmation(
                                tool_name,
                                {**args_dict, "reason": tool_res.get("confirm_reason", "Window may have unsaved work")},
                            )
                            if approved:
                                # Brick 7: screen tools re-run with confirm_sensitive,
                                # window tools with confirm_unsaved (schema-checked keys only).
                                _allowed = set(spec.parameters.get("properties", {}).keys())
                                _retry = {**args_dict}
                                if "confirm_unsaved" in _allowed:
                                    _retry["confirm_unsaved"] = True
                                if "confirm_sensitive" in _allowed:
                                    _retry["confirm_sensitive"] = True
                                tool_res = await asyncio.to_thread(
                                    execute_tool,
                                    tool_name,
                                    _retry,
                                    memory,
                                    "llm",
                                )
                            else:
                                tool_res = {"ok": False, "verified": True, "message": f"Cancelled closing {tool_name} to preserve unsaved changes."}
                        elif tool_res.get("needs_force_confirmation") and tool_name == "close_app":
                            approved = await request_confirmation(
                                "close_app (force)",
                                {**args_dict, "still_running": tool_res.get("still_running", [])},
                            )
                            if approved:
                                tool_res = await asyncio.to_thread(
                                    execute_tool,
                                    tool_name,
                                    {**args_dict, "force": True, "confirm_unsaved": True},
                                    memory,
                                    "llm",
                                )

                    if not tool_res.get("ok") and not tool_res.get("needs_slot"):
                        has_tool_error = True

                if session_context is not None:
                    session_context.record_tool_execution(tool_name, args_dict, tool_res)
                    if tool_name == "create_document" and tool_res.get("needs_slot") == "title":
                        session_context.set_pending_question(
                            action="create_document",
                            missing_slot="title",
                            question=str(tool_res.get("message", "What title?")),
                            partial_args=args_dict,
                        )
                executed_tools.append(tool_name)
                if tool_res.get("message"):
                    tool_outcomes.append(str(tool_res["message"]))

            await emit_event(
                {
                    "type": "step",
                    "step_num": tool_steps,
                    "max_steps": MAX_TOOL_STEPS,
                    "tool": tool_name,
                    "status": "done" if tool_res.get("ok") else "failed",
                    "detail": tool_res.get("message", ""),
                }
            )

            tool_msg = {
                "role": "tool",
                "tool_call_id": tc["id"],
                "name": tool_name,
                "content": _compact_tool_result_for_llm(tool_name, tool_res),
            }
            private_messages.append(tool_msg)
            if not session_tainted_personal:
                public_messages.append(dict(tool_msg))

        # If a tool failure occurred during the loop, reinforce EDITH zero-humour guidance for next turn
        if has_tool_error:
            err_mode, err_meta = select_effective_mode(
                user_text,
                cfg,
                memory=memory,
                session_context=session_context,
                has_error=True,
            )
            mode = err_mode
            mode_meta = err_meta
            edith_note = {
                "role": "system",
                "content": build_mode_directive(err_mode, err_meta, address_style, has_tool_error=True),
            }
            private_messages.append(edith_note)
            if not session_tainted_personal:
                public_messages.append(dict(edith_note))

    fallback = format_spoken_reply(" ".join(tool_outcomes[-3:])) if tool_outcomes else f"Stopped after {MAX_TOOL_STEPS} tool steps."
    if session_context is not None:
        session_context.update_from_turn(user_text, fallback, tools_called=executed_tools)
    return {
        "ok": True,
        "cancelled": False,
        "reply": fallback,
        "provider": provider_used,
        "steps": tool_steps,
        "mode": mode,
        "is_personal": session_tainted_personal,
    }
