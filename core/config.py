"""Configuration management, thread limits, and Windows path resolution for JET."""

from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import threading
from typing import Any
from urllib.parse import quote_plus

try:
    from dotenv import load_dotenv, dotenv_values
except ImportError:  # Linux test env without deps
    def load_dotenv(*a, **k):
        return False
    def dotenv_values(*a, **k):
        return {}
try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "jet.db"
ENV_PATH = BASE_DIR / ".env"

_CONFIG_LOCK = threading.RLock()

# Known Folder GUIDs for Windows Desktop, Documents, Downloads
_KNOWN_FOLDER_GUIDS = {
    "desktop": "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}",
    "documents": "{FDD39AD0-238F-46AF-ADB4-6C85480369C7}",
    "downloads": "{374DE290-123F-4565-9164-39C4925E467B}",
}

DEFAULT_VOICES = [
    {"id": "en-GB-RyanNeural", "label": "Ryan (British, Jarvis-style)"},
    {"id": "en-GB-ThomasNeural", "label": "Thomas (British)"},
    {"id": "en-IN-PrabhatNeural", "label": "Prabhat (Indian English)"},
    {"id": "en-US-ChristopherNeural", "label": "Christopher (American)"},
    {"id": "en-AU-WilliamNeural", "label": "William (Australian)"},
    {"id": "hi-IN-MadhurNeural", "label": "Madhur (Hindi)"},
]

DEFAULT_WAKE_PHRASES = [
    {"phrase": "Hey Jet", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Yo Jet", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Hi Jet", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Hello Jet", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Oho Jet", "enabled": True, "sensitivity": 0.6},
    {"phrase": "Okay Jet", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Jet wake up", "enabled": True, "sensitivity": 0.55},
    {"phrase": "Jet", "enabled": False, "sensitivity": 0.45},
]

DEFAULT_NEWS_FEEDS = [
    {
        "id": "the_hindu",
        "name": "The Hindu (India)",
        "url": "https://www.thehindu.com/news/national/feeder/default.rss",
        "category": "india",
        "enabled": True,
    },
    {
        "id": "indian_express",
        "name": "Indian Express (India)",
        "url": "https://indianexpress.com/feed/",
        "category": "india",
        "enabled": True,
    },
    {
        "id": "bbc_india",
        "name": "BBC News (India)",
        "url": "https://feeds.bbci.co.uk/news/world/asia/india/rss.xml",
        "category": "india",
        "enabled": True,
    },
    {
        "id": "toi_top",
        "name": "Times of India",
        "url": "https://timesofindia.indiatimes.com/rssfeedstopstories.cms",
        "category": "india",
        "enabled": False,
    },
    {
        "id": "bbc_tech",
        "name": "BBC Technology",
        "url": "https://feeds.bbci.co.uk/news/technology/rss.xml",
        "category": "tech",
        "enabled": True,
    },
    {
        "id": "techcrunch",
        "name": "TechCrunch",
        "url": "https://techcrunch.com/feed/",
        "category": "tech",
        "enabled": True,
    },
    {
        "id": "hindu_tech",
        "name": "The Hindu (Tech)",
        "url": "https://www.thehindu.com/sci-tech/technology/feeder/default.rss",
        "category": "tech",
        "enabled": False,
    },
    {
        "id": "the_verge",
        "name": "The Verge",
        "url": "https://www.theverge.com/rss/index.xml",
        "category": "tech",
        "enabled": False,
    },
]

FORBIDDEN_GROQ_MODELS = {"qwen/qwen3.8-27b"}

DEFAULT_CONFIG: dict[str, Any] = {
    "server": {"host": "127.0.0.1", "port": 8765},
    "cpu_threads": 4,
    "models": {
        "groq_model": "openai/gpt-oss-20b",
        "groq_models": ["openai/gpt-oss-20b", "openai/gpt-oss-120b"],
        "groq_daily_limit_per_model": 100,
        "groq_stt_model": "whisper-large-v3-turbo",
        "groq_stt_daily_limit": 100,
        "stt_mode": "auto",
        "ollama_url": "http://localhost:11434",
        "ollama_model": "phi4-mini",
        "ollama_num_ctx": 2048,
        "ollama_keep_alive": "2m",
        "local_stt_model": "base",
        "local_stt_compute_type": "int8",
    },
    "providers": {
        "order": ["groq", "gemini", "openrouter", "ollama"],
        "privacy_filter": True,
        "openrouter_privacy_filter": True,
        "budget_guard_threshold": 0.80,
        "groq": {
            "enabled": True,
            "models": ["openai/gpt-oss-20b", "openai/gpt-oss-120b"],
            "daily_limit_per_model": 100,
        },
        "gemini": {
            "enabled": True,
            "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
            "models": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3-flash-preview"],
            "daily_limit": 250,
            "privacy_locked": True,
        },
        "openrouter": {
            "enabled": True,
            "base_url": "https://openrouter.ai/api/v1",
            "models": [
                "google/gemma-4-26b-a4b-it:free",
                "nvidia/nemotron-3.5-lightning:free",
                "z-ai/glm-5.3:free",
            ],
            "daily_limit": 50,
        },
        "ollama": {
            "enabled": True,
            "models": ["phi4-mini"],
        },
    },
    "voice": {
        "name": "en-GB-RyanNeural",
        "speed": "+0%",
        "pitch": "+0Hz",
        "available_voices": DEFAULT_VOICES,
    },
    "personality": "formal",
    "personality_settings": {
        "mode": "auto",
        "humour": 55,
        "formality": 70,
        "proactive_suggestions": True,
    },
    # Brick 5 memory + behaviour learning (local only; see core/learning_engine.py)
    "learning": {
        "enabled": True,
        "proactive_offers": True,
        "nightly_hour": 2,
        "min_pattern_support": 3,
        "sequence_min_support": 3,
        "decay_half_life_days": 30.0,
        "explicit_confidence_floor": 0.6,
        "max_recall_items": 5,
        "max_recall_chars": 900,
        "offer_reject_suppress_threshold": 2,
        "offer_suppress_days": 30,
        "action_log_window": 2000,
        "routine_max_steps": 8,
    },
    "orb_density": "medium",
    "wake_phrases": DEFAULT_WAKE_PHRASES,
    "greeting": {
        "enabled": True,
        "address_style": "sir",
        "quiet_hours_start": "23:00",
        "quiet_hours_end": "07:00",
        "briefing_enabled": True,
    },
    "hands_free": {
        "enabled": True,
        "muted": False,
        "chime_enabled": True,
        "pause_in_quiet_hours": True,
        "vad_silence_sec": 1.2,
        "max_command_sec": 30.0,
        "no_command_timeout_sec": 5.0,
        "conversation_window_sec": 20.0,
        "natural_interruption": True,
        "natural_interruption_sensitivity": 0.55,
    },
    "speaker_verification": {
        "enabled": True,
        "mode": "owner_only",
        "threshold": 0.62,
        "model_path": "models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
    },
    "weather": {
        "city": "Nagpur, Maharashtra",
        "latitude": 21.1458,
        "longitude": 79.0882,
        "timezone": "Asia/Kolkata",
        "cache_minutes": 30,
    },
    "news": {
        "feeds": DEFAULT_NEWS_FEEDS,
        "max_items": 6,
    },
    "allowed_folders": [
        "~",
        "~/Desktop",
        "~/Documents",
        "~/Downloads",
        "D:\\Clips",
    ],
    "app_shortcuts": {
        "notepad": "notepad.exe",
        "calculator": "calc.exe",
        "calc": "calc.exe",
        "paint": "mspaint.exe",
        "explorer": "explorer.exe",
        "files": "explorer.exe",
        "file explorer": "explorer.exe",
        "task manager": "taskmgr.exe",
        "taskmgr": "taskmgr.exe",
        "settings": "ms-settings:",
        "snipping tool": "ms-screenclip:",
        "edge": "msedge.exe",
        "microsoft edge": "msedge.exe",
        "chrome": "chrome.exe",
        "google chrome": "chrome.exe",
        "firefox": "firefox.exe",
        "vscode": "Code.exe",
        "vs code": "Code.exe",
        "visual studio code": "Code.exe",
        "spotify": "spotify:",
        "clock": "ms-clock:",
        "store": "ms-windows-store:",
    },
}


def apply_thread_limits(max_threads: int = 4) -> None:
    """Cap CPU threads at max_threads across numerical, ML, and audio backends."""
    cap = str(max(1, min(int(max_threads), 4)))
    for var in (
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "VECLIB_MAXIMUM_THREADS",
        "TORCH_NUM_THREADS",
        "CT2_NUM_THREADS",
        "ORT_INTRA_OP_NUM_THREADS",
        "ORT_INTER_OP_NUM_THREADS",
    ):
        os.environ[var] = cap


def _read_env_key(name: str) -> str:
    """Read a key with .env taking precedence over stale OS env vars (V3.1 audit fix)."""
    try:
        vals = dotenv_values(ENV_PATH) or {}
        v = str(vals.get(name) or "").strip()
        if v:
            return v
    except Exception:
        pass
    load_dotenv(ENV_PATH, override=True)
    return os.environ.get(name, "").strip()


def init_environment() -> None:
    """Load .env (.env wins over stale environment variables) and apply thread limits."""
    load_dotenv(ENV_PATH, override=True)
    cfg = load_config()
    apply_thread_limits(cfg.get("cpu_threads", 4))


def get_groq_api_key() -> str:
    """Return GROQ_API_KEY from environment/.env (never log or expose)."""
    return _read_env_key("GROQ_API_KEY")


def get_gemini_api_key() -> str:
    """Return GEMINI_API_KEY from environment/.env (never log or expose)."""
    return _read_env_key("GEMINI_API_KEY")


def get_openrouter_api_key() -> str:
    """Return OPENROUTER_API_KEY from environment/.env (never log or expose)."""
    return _read_env_key("OPENROUTER_API_KEY")


def _normalize_provider_config(cfg: dict[str, Any]) -> None:
    """Normalize provider routing order and strip forbidden models."""
    providers = cfg.setdefault("providers", copy.deepcopy(DEFAULT_CONFIG["providers"]))
    valid_order = ["groq", "gemini", "openrouter", "ollama"]
    raw_order = providers.get("order") or list(valid_order)
    order: list[str] = []
    for p in raw_order:
        key = str(p).strip().lower()
        if key in valid_order and key not in order:
            order.append(key)
    for p in valid_order:
        if p not in order:
            order.append(p)
    providers["order"] = order
    providers["privacy_filter"] = bool(providers.get("privacy_filter", True))
    providers["openrouter_privacy_filter"] = bool(providers.get("openrouter_privacy_filter", True))
    try:
        providers["budget_guard_threshold"] = round(
            max(0.5, min(0.95, float(providers.get("budget_guard_threshold", 0.80)))), 2
        )
    except (TypeError, ValueError):
        providers["budget_guard_threshold"] = 0.80

    groq_p = providers.setdefault("groq", copy.deepcopy(DEFAULT_CONFIG["providers"]["groq"]))
    g_models = groq_p.get("models") or cfg.get("models", {}).get("groq_models") or ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    cleaned_g = [str(m).strip() for m in g_models if str(m).strip() and str(m).strip() not in FORBIDDEN_GROQ_MODELS]
    groq_p["models"] = cleaned_g or ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
    cfg.setdefault("models", {})["groq_models"] = list(groq_p["models"])
    cfg["models"]["groq_model"] = groq_p["models"][0]
    groq_p["enabled"] = bool(groq_p.get("enabled", True))

    gem_p = providers.setdefault("gemini", copy.deepcopy(DEFAULT_CONFIG["providers"]["gemini"]))
    gem_p["enabled"] = bool(gem_p.get("enabled", True))
    gem_p["privacy_locked"] = True
    gem_models = [str(m).strip() for m in (gem_p.get("models") or []) if str(m).strip()]
    gem_p["models"] = gem_models or list(DEFAULT_CONFIG["providers"]["gemini"]["models"])

    or_p = providers.setdefault("openrouter", copy.deepcopy(DEFAULT_CONFIG["providers"]["openrouter"]))
    or_p["enabled"] = bool(or_p.get("enabled", True))
    or_models = [str(m).strip() for m in (or_p.get("models") or []) if str(m).strip()]
    or_p["models"] = or_models or list(DEFAULT_CONFIG["providers"]["openrouter"]["models"])

    ol_p = providers.setdefault("ollama", copy.deepcopy(DEFAULT_CONFIG["providers"]["ollama"]))
    ol_p["enabled"] = bool(ol_p.get("enabled", True))
    ol_models = [str(m).strip() for m in (ol_p.get("models") or []) if str(m).strip()]
    ol_p["models"] = ol_models or [str(cfg.get("models", {}).get("ollama_model", "phi4-mini"))]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def _normalize_learning_config(cfg: dict[str, Any]) -> None:
    """Clamp Brick 5 learning settings to safe ranges (8 GB RAM, local only)."""
    learning = cfg.setdefault("learning", copy.deepcopy(DEFAULT_CONFIG["learning"]))
    defaults = DEFAULT_CONFIG["learning"]
    for key in ("enabled", "proactive_offers"):
        learning[key] = bool(learning.get(key, defaults[key]))
    int_ranges = {
        "nightly_hour": (0, 23), "min_pattern_support": (2, 50),
        "sequence_min_support": (2, 50), "max_recall_items": (1, 10),
        "max_recall_chars": (120, 4000), "offer_reject_suppress_threshold": (1, 10),
        "offer_suppress_days": (1, 365), "action_log_window": (100, 10000),
        "routine_max_steps": (1, 16),
    }
    for key, (lo, hi) in int_ranges.items():
        try:
            learning[key] = max(lo, min(hi, int(learning.get(key, defaults[key]))))
        except (TypeError, ValueError):
            learning[key] = defaults[key]
    for key, (lo, hi) in {"decay_half_life_days": (1.0, 365.0),
                          "explicit_confidence_floor": (0.0, 1.0)}.items():
        try:
            learning[key] = max(lo, min(hi, float(learning.get(key, defaults[key]))))
        except (TypeError, ValueError):
            learning[key] = defaults[key]


def load_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load config.json merged with defaults."""
    target = config_path or CONFIG_PATH
    with _CONFIG_LOCK:
        if not target.exists():
            save_config(DEFAULT_CONFIG, target)
            return copy.deepcopy(DEFAULT_CONFIG)
        with target.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        merged = _deep_merge(DEFAULT_CONFIG, raw)
        # Ensure forbidden models never enter rotation
        models = merged.get("models", {})
        raw_list = models.get("groq_models") or ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
        models["groq_models"] = [m for m in raw_list if m not in FORBIDDEN_GROQ_MODELS] or [
            "openai/gpt-oss-20b",
            "openai/gpt-oss-120b",
        ]
        if models.get("stt_mode") not in ("auto", "cloud", "local"):
            models["stt_mode"] = "auto"
        if merged.get("orb_density") not in ("low", "medium", "high"):
            merged["orb_density"] = "medium"
        _normalize_provider_config(merged)
        _normalize_learning_config(merged)
        return merged


def save_config(cfg: dict[str, Any], config_path: Path | None = None) -> dict[str, Any]:
    """Persist config.json atomically and return saved dict."""
    target = config_path or CONFIG_PATH
    with _CONFIG_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, target)
        return copy.deepcopy(cfg)


def normalize_rate(value: Any) -> str:
    """Normalize speed value to edge-tts rate string like '+0%' or '-15%'."""
    if isinstance(value, (int, float)):
        num = int(round(value))
    else:
        match = re.search(r"([+-]?\d+)", str(value or "0"))
        num = int(match.group(1)) if match else 0
    num = max(-50, min(100, num))
    return f"{num:+d}%"


def normalize_pitch(value: Any) -> str:
    """Normalize pitch value to edge-tts pitch string like '+0Hz' or '-10Hz'."""
    if isinstance(value, (int, float)):
        num = int(round(value))
    else:
        match = re.search(r"([+-]?\d+)", str(value or "0"))
        num = int(match.group(1)) if match else 0
    num = max(-50, min(50, num))
    return f"{num:+d}Hz"


def update_config(patch: dict[str, Any], config_path: Path | None = None) -> dict[str, Any]:
    """Validate and apply settings updates from UI/API."""
    with _CONFIG_LOCK:
        cfg = load_config(config_path)

        if "voice" in patch and isinstance(patch["voice"], dict):
            vp = patch["voice"]
            valid_voice_ids = {v["id"] for v in cfg["voice"]["available_voices"]}
            if "name" in vp and vp["name"] in valid_voice_ids:
                cfg["voice"]["name"] = vp["name"]
            if "speed" in vp:
                cfg["voice"]["speed"] = normalize_rate(vp["speed"])
            if "pitch" in vp:
                cfg["voice"]["pitch"] = normalize_pitch(vp["pitch"])

        if "personality" in patch and patch["personality"] in ("formal", "casual"):
            cfg["personality"] = patch["personality"]
            if "personality_settings" not in patch:
                cfg.setdefault("personality_settings", dict(DEFAULT_CONFIG["personality_settings"]))
                if patch["personality"] == "casual":
                    cfg["personality_settings"].update({"mode": "friday", "formality": 30, "humour": 75})
                else:
                    cfg["personality_settings"].update({"mode": "auto", "formality": 70, "humour": 55})

        if "personality_settings" in patch and isinstance(patch["personality_settings"], dict):
            psp = patch["personality_settings"]
            ps_cfg = cfg.setdefault("personality_settings", dict(DEFAULT_CONFIG["personality_settings"]))
            if psp.get("mode") in ("auto", "jarvis", "friday", "edith"):
                ps_cfg["mode"] = psp["mode"]
            for ikey in ("humour", "formality"):
                if ikey in psp:
                    try:
                        ps_cfg[ikey] = max(0, min(100, int(psp[ikey])))
                    except (TypeError, ValueError):
                        pass
            if "proactive_suggestions" in psp:
                ps_cfg["proactive_suggestions"] = bool(psp["proactive_suggestions"])
            cfg["personality"] = "formal" if int(ps_cfg.get("formality", 70)) >= 50 else "casual"

        if "providers" in patch and isinstance(patch["providers"], dict):
            pp = patch["providers"]
            p_cfg = cfg.setdefault("providers", copy.deepcopy(DEFAULT_CONFIG["providers"]))
            if isinstance(pp.get("order"), list):
                p_cfg["order"] = [str(x).strip().lower() for x in pp["order"] if str(x).strip()]
            if "privacy_filter" in pp:
                p_cfg["privacy_filter"] = bool(pp["privacy_filter"])
            if "openrouter_privacy_filter" in pp:
                p_cfg["openrouter_privacy_filter"] = bool(pp["openrouter_privacy_filter"])
            if "budget_guard_threshold" in pp:
                try:
                    p_cfg["budget_guard_threshold"] = round(
                        max(0.5, min(0.95, float(pp["budget_guard_threshold"]))), 2
                    )
                except (TypeError, ValueError):
                    pass
            for pname in ("groq", "gemini", "openrouter", "ollama"):
                if isinstance(pp.get(pname), dict):
                    sub_patch = pp[pname]
                    sub_cfg = p_cfg.setdefault(pname, {})
                    if "enabled" in sub_patch:
                        sub_cfg["enabled"] = bool(sub_patch["enabled"])
                    if isinstance(sub_patch.get("models"), list):
                        sub_models = [str(m).strip() for m in sub_patch["models"] if str(m).strip()]
                        if pname == "groq":
                            sub_models = [m for m in sub_models if m not in FORBIDDEN_GROQ_MODELS]
                        if sub_models:
                            sub_cfg["models"] = sub_models
                    elif isinstance(sub_patch.get("models"), str):
                        sub_models = [m.strip() for m in sub_patch["models"].split(",") if m.strip()]
                        if pname == "groq":
                            sub_models = [m for m in sub_models if m not in FORBIDDEN_GROQ_MODELS]
                        if sub_models:
                            sub_cfg["models"] = sub_models
                    for lkey in ("daily_limit", "daily_limit_per_model"):
                        if lkey in sub_patch:
                            try:
                                sub_cfg[lkey] = max(1, min(10000, int(sub_patch[lkey])))
                            except (TypeError, ValueError):
                                pass
                    if pname == "ollama" and sub_cfg.get("models"):
                        cfg["models"]["ollama_model"] = sub_cfg["models"][0]
            _normalize_provider_config(cfg)

        if "learning" in patch and isinstance(patch["learning"], dict):
            lp = patch["learning"]
            l_cfg = cfg.setdefault("learning", copy.deepcopy(DEFAULT_CONFIG["learning"]))
            for key in DEFAULT_CONFIG["learning"]:
                if key in lp:
                    l_cfg[key] = lp[key]
            _normalize_learning_config(cfg)

        if "orb_density" in patch and patch["orb_density"] in ("low", "medium", "high"):
            cfg["orb_density"] = patch["orb_density"]

        if "stt_mode" in patch and patch["stt_mode"] in ("auto", "cloud", "local"):
            cfg["models"]["stt_mode"] = patch["stt_mode"]

        if "models" in patch and isinstance(patch["models"], dict):
            mp = patch["models"]
            if mp.get("stt_mode") in ("auto", "cloud", "local"):
                cfg["models"]["stt_mode"] = mp["stt_mode"]
            if isinstance(mp.get("groq_models"), list):
                cleaned_models = [
                    str(m).strip()
                    for m in mp["groq_models"]
                    if str(m).strip() and str(m).strip() not in FORBIDDEN_GROQ_MODELS
                ]
                if cleaned_models:
                    cfg["models"]["groq_models"] = cleaned_models
                    cfg["models"]["groq_model"] = cleaned_models[0]

        if "wake_phrases" in patch and isinstance(patch["wake_phrases"], list):
            existing = {item["phrase"].lower(): item for item in cfg["wake_phrases"]}
            updated_list = []
            seen = set()
            for item in patch["wake_phrases"]:
                if not isinstance(item, dict) or not item.get("phrase"):
                    continue
                phrase = str(item["phrase"]).strip()
                key = phrase.lower()
                if key in seen:
                    continue
                seen.add(key)
                base_item = existing.get(key, {"phrase": phrase, "enabled": False, "sensitivity": 0.55})
                sens = float(item.get("sensitivity", base_item.get("sensitivity", 0.55)))
                sens = round(max(0.1, min(1.0, sens)), 2)
                updated_list.append({
                    "phrase": base_item["phrase"],
                    "enabled": bool(item.get("enabled", base_item.get("enabled", False))),
                    "sensitivity": sens,
                })
            if updated_list:
                cfg["wake_phrases"] = updated_list

        if "greeting" in patch and isinstance(patch["greeting"], dict):
            gp = patch["greeting"]
            if "enabled" in gp:
                cfg["greeting"]["enabled"] = bool(gp["enabled"])
            if "briefing_enabled" in gp:
                cfg["greeting"]["briefing_enabled"] = bool(gp["briefing_enabled"])
            if "address_style" in gp:
                style = str(gp["address_style"]).strip()[:24]
                if style:
                    cfg["greeting"]["address_style"] = style
            for time_key in ("quiet_hours_start", "quiet_hours_end"):
                if time_key in gp and re.match(r"^\d{2}:\d{2}$", str(gp[time_key]).strip()):
                    hh, mm = map(int, str(gp[time_key]).strip().split(":"))
                    if 0 <= hh <= 23 and 0 <= mm <= 59:
                        cfg["greeting"][time_key] = f"{hh:02d}:{mm:02d}"

        if "hands_free" in patch and isinstance(patch["hands_free"], dict):
            hf = patch["hands_free"]
            for bkey in ("enabled", "muted", "chime_enabled", "pause_in_quiet_hours", "natural_interruption"):
                if bkey in hf:
                    cfg["hands_free"][bkey] = bool(hf[bkey])
            for fkey, lo, hi in (
                ("vad_silence_sec", 0.5, 4.0),
                ("max_command_sec", 5.0, 60.0),
                ("no_command_timeout_sec", 2.0, 15.0),
                ("conversation_window_sec", 5.0, 45.0),
                ("natural_interruption_sensitivity", 0.0, 1.0),
            ):
                if fkey in hf:
                    try:
                        cfg["hands_free"][fkey] = round(max(lo, min(hi, float(hf[fkey]))), 2)
                    except (TypeError, ValueError):
                        pass

        if "speaker_verification" in patch and isinstance(patch["speaker_verification"], dict):
            sv = patch["speaker_verification"]
            cfg.setdefault("speaker_verification", dict(DEFAULT_CONFIG["speaker_verification"]))
            if "enabled" in sv:
                cfg["speaker_verification"]["enabled"] = bool(sv["enabled"])
            if sv.get("mode") in ("owner_only", "anyone"):
                cfg["speaker_verification"]["mode"] = sv["mode"]
            if "threshold" in sv:
                try:
                    cfg["speaker_verification"]["threshold"] = round(
                        max(0.35, min(0.90, float(sv["threshold"]))), 2
                    )
                except (TypeError, ValueError):
                    pass
            if sv.get("model_path"):
                cfg["speaker_verification"]["model_path"] = str(sv["model_path"]).strip()[:240]

        if "weather" in patch and isinstance(patch["weather"], dict):
            wp = patch["weather"]
            prev_city = str(cfg["weather"].get("city", "")).strip()
            new_city = str(wp.get("city", prev_city)).strip()[:120]
            has_explicit_coords = "latitude" in wp and "longitude" in wp and wp["latitude"] is not None and wp["longitude"] is not None
            if new_city:
                if has_explicit_coords:
                    try:
                        lat = round(max(-90.0, min(90.0, float(wp["latitude"]))), 4)
                        lon = round(max(-180.0, min(180.0, float(wp["longitude"]))), 4)
                        cfg["weather"]["city"] = new_city
                        cfg["weather"]["latitude"] = lat
                        cfg["weather"]["longitude"] = lon
                        if wp.get("timezone"):
                            cfg["weather"]["timezone"] = str(wp["timezone"]).strip()[:64]
                    except (TypeError, ValueError):
                        pass
                elif new_city.lower() != prev_city.lower():
                    geo = geocode_city_sync(new_city)
                    if geo:
                        cfg["weather"]["city"] = geo["display_name"]
                        cfg["weather"]["latitude"] = geo["latitude"]
                        cfg["weather"]["longitude"] = geo["longitude"]
                        cfg["weather"]["timezone"] = geo.get("timezone") or cfg["weather"].get("timezone", "auto")
                    else:
                        cfg["weather"]["city"] = new_city
            if "cache_minutes" in wp:
                try:
                    cfg["weather"]["cache_minutes"] = max(5, min(120, int(wp["cache_minutes"])))
                except (TypeError, ValueError):
                    pass

        if "news" in patch and isinstance(patch["news"], dict):
            np_cfg = patch["news"]
            if isinstance(np_cfg.get("feeds"), list):
                existing_feeds = {f["id"]: f for f in cfg["news"].get("feeds", []) if f.get("id")}
                updated_feeds: list[dict[str, Any]] = []
                seen_ids: set[str] = set()
                for item in np_cfg["feeds"]:
                    if not isinstance(item, dict):
                        continue
                    fid = str(item.get("id", "")).strip()
                    if not fid or fid in seen_ids:
                        continue
                    seen_ids.add(fid)
                    base = existing_feeds.get(fid, {})
                    name = str(item.get("name") or base.get("name") or fid).strip()[:80]
                    url = str(item.get("url") or base.get("url") or "").strip()
                    cat = str(item.get("category") or base.get("category") or "general").strip()[:32]
                    if not url.startswith(("http://", "https://")):
                        continue
                    updated_feeds.append(
                        {
                            "id": fid,
                            "name": name,
                            "url": url,
                            "category": cat,
                            "enabled": bool(item.get("enabled", base.get("enabled", True))),
                        }
                    )
                if updated_feeds:
                    cfg["news"]["feeds"] = updated_feeds
            if "max_items" in np_cfg:
                try:
                    cfg["news"]["max_items"] = max(2, min(15, int(np_cfg["max_items"])))
                except (TypeError, ValueError):
                    pass

        return save_config(cfg, config_path)


def geocode_city_sync(city_name: str, raise_on_error: bool = False) -> dict[str, Any] | None:
    """Resolve city name to latitude, longitude, timezone via Open-Meteo Geocoding API."""
    query = str(city_name or "").strip()
    if not query:
        return None
    # Strip trailing ", State" for cleaner Open-Meteo search if needed, while trying full query first
    candidates = [query]
    if "," in query:
        candidates.append(query.split(",", 1)[0].strip())

    last_exc: Exception | None = None
    for q in candidates:
        if not q:
            continue
        try:
            url = f"https://geocoding-api.open-meteo.com/v1/search?name={quote_plus(q)}&count=3&language=en&format=json"
            with httpx.Client(timeout=6.0) as client:
                resp = client.get(url)
                resp.raise_for_status()
                data = resp.json()
                results = data.get("results") or []
                if results:
                    top = results[0]
                    name = str(top.get("name", q)).strip()
                    admin1 = str(top.get("admin1", "")).strip()
                    country = str(top.get("country", "")).strip()
                    parts = [name]
                    if admin1 and admin1.lower() != name.lower():
                        parts.append(admin1)
                    elif country:
                        parts.append(country)
                    return {
                        "display_name": ", ".join(parts),
                        "latitude": round(float(top["latitude"]), 4),
                        "longitude": round(float(top["longitude"]), 4),
                        "timezone": str(top.get("timezone") or "auto"),
                    }
        except Exception as exc:
            last_exc = exc
            continue
    if raise_on_error and last_exc is not None:
        raise last_exc
    return None


def _get_windows_known_folder(name: str) -> Path | None:
    """Resolve Windows Shell Known Folder (supports OneDrive redirection)."""
    guid_str = _KNOWN_FOLDER_GUIDS.get(name.lower())
    if not guid_str or os.name != "nt":
        return None
    try:
        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", wintypes.BYTE * 8),
            ]

        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        guid = GUID()
        ole32.CLSIDFromString(ctypes.c_wchar_p(guid_str), ctypes.byref(guid))
        path_ptr = ctypes.c_wchar_p()
        hr = shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(path_ptr))
        if hr == 0 and path_ptr.value:
            resolved = Path(path_ptr.value)
            ole32.CoTaskMemFree(path_ptr)
            return resolved
    except Exception:
        return None
    return None


def get_named_folders() -> dict[str, Path]:
    """Return resolved paths for desktop, documents, downloads, clips, home."""
    home = Path.home().resolve()
    desktop = _get_windows_known_folder("desktop") or (home / "Desktop")
    documents = _get_windows_known_folder("documents") or (home / "Documents")
    downloads = _get_windows_known_folder("downloads") or (home / "Downloads")
    clips = Path("D:\\Clips")
    return {
        "home": home,
        "desktop": desktop.resolve() if desktop.exists() else desktop,
        "documents": documents.resolve() if documents.exists() else documents,
        "downloads": downloads.resolve() if downloads.exists() else downloads,
        "clips": clips.resolve() if clips.exists() else clips,
    }


def get_allowed_roots() -> list[Path]:
    """Return canonical allowed root directories for file operations."""
    folders = get_named_folders()
    roots: list[Path] = []
    seen = set()
    for p in folders.values():
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        key = str(rp).lower()
        if key not in seen:
            seen.add(key)
            roots.append(rp)
    return roots


def is_path_allowed(candidate: str | Path) -> tuple[bool, Path | None, str]:
    """Validate that candidate resolves strictly inside allowed roots and is not a secret file."""
    raw = str(candidate).strip()
    if not raw:
        return False, None, "Empty path."
    if raw.startswith("\\\\") or raw.startswith("//"):
        return False, None, "Network UNC paths are not allowed."

    # Support friendly aliases like "desktop/foo.txt" or "~/foo.txt"
    named = get_named_folders()
    lowered = raw.replace("/", "\\").lower()
    for alias in ("desktop", "documents", "downloads", "clips"):
        if lowered == alias:
            raw = str(named[alias])
            break
        prefix = alias + "\\"
        if lowered.startswith(prefix):
            raw = str(named[alias] / raw[len(prefix):])
            break

    try:
        expanded = Path(os.path.expandvars(raw)).expanduser()
        resolved = expanded.resolve()
    except Exception as exc:
        return False, None, f"Invalid path: {exc}"

    if resolved.name.lower().startswith(".env"):
        return False, None, "Access to .env files is restricted."

    for root in get_allowed_roots():
        try:
            if resolved == root or resolved.is_relative_to(root):
                return True, resolved, ""
        except Exception:
            continue

    return False, None, (
        f"Path '{resolved}' is outside allowed folders "
        "(user home, Desktop, Documents, Downloads, D:\\Clips)."
    )
