"""Brick 7 first-run setup logic (testable, UI-independent).

Keys are written only to the local ``.env`` next to the backend and are never
returned, logged, or echoed: every response carries key *names* and booleans.
Only the three known provider keys are accepted, values with whitespace or
newlines are rejected (dotenv injection guard), and unrelated existing
``.env`` lines are preserved.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Callable

from core.config import ENV_PATH, load_config

ALLOWED_ENV_KEYS = ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY")
_KEY_NAME_BY_PROVIDER = {
    "groq": "GROQ_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
_MAX_KEY_LEN = 512


def _validate_key_value(name: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > _MAX_KEY_LEN or any(c.isspace() for c in text) or '"' in text or "'" in text:
        raise ValueError(
            f"{name} looks invalid (keys contain no spaces or quotes). Nothing was saved.")
    return text


def validate_setup_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize/validate a setup payload; raises ValueError with a safe message."""
    if not isinstance(payload, dict):
        raise ValueError("Setup payload must be an object.")
    keys_in = payload.get("keys") or {}
    if not isinstance(keys_in, dict):
        raise ValueError("'keys' must be an object.")
    keys: dict[str, str] = {}
    for raw_name, raw_value in keys_in.items():
        name = str(raw_name).strip().upper()
        # Accept provider names ("groq") as aliases for the env var names.
        name = _KEY_NAME_BY_PROVIDER.get(name.lower(), name)
        if name not in ALLOWED_ENV_KEYS:
            raise ValueError(f"Unsupported key '{raw_name}'. Only {', '.join(ALLOWED_ENV_KEYS)} are stored.")
        value = _validate_key_value(name, raw_value)
        if value:
            keys[name] = value

    location: dict[str, Any] = {}
    loc_in = payload.get("location") or {}
    if loc_in:
        if not isinstance(loc_in, dict):
            raise ValueError("'location' must be an object.")
        city = str(loc_in.get("city") or "").strip()[:120]
        if city:
            location["city"] = city
        for field, lo, hi in (("latitude", -90.0, 90.0), ("longitude", -180.0, 180.0)):
            if loc_in.get(field) is not None:
                try:
                    location[field] = round(max(lo, min(hi, float(loc_in[field]))), 4)
                except (TypeError, ValueError):
                    raise ValueError(f"'{field}' must be a number.") from None
        if ("latitude" in location) != ("longitude" in location):
            raise ValueError("Provide both latitude and longitude, or neither (city lookup).")
        tz = str(loc_in.get("timezone") or "").strip()[:64]
        if tz:
            if not re.match(r"^[A-Za-z0-9_+\-/]+$", tz):
                raise ValueError("'timezone' must be an IANA name like Asia/Kolkata.")
            location["timezone"] = tz
    return {"keys": keys, "location": location}


def write_env_keys(keys: dict[str, str], env_path: Path | str | None = None) -> list[str]:
    """Merge keys into .env atomically, preserving other lines. Returns saved names."""
    target = Path(env_path) if env_path else ENV_PATH
    clean = {k: _validate_key_value(k, v) for k, v in keys.items()
             if k in ALLOWED_ENV_KEYS and str(v or "").strip()}
    if not clean:
        return []
    existing_lines: list[str] = []
    if target.exists():
        existing_lines = target.read_text(encoding="utf-8", errors="ignore").splitlines()
    remaining = dict(clean)
    out_lines: list[str] = []
    for line in existing_lines:
        match = re.match(r"^\s*([A-Z0-9_]+)\s*=", line)
        if match and match.group(1) in remaining:
            out_lines.append(f"{match.group(1)}={remaining.pop(match.group(1))}")
        else:
            out_lines.append(line)
    for name in ALLOWED_ENV_KEYS:
        if name in remaining:
            out_lines.append(f"{name}={remaining.pop(name)}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".env.tmp")
    tmp.write_text("\n".join(out_lines).rstrip("\n") + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass  # Windows ACLs differ; best effort only
    os.replace(tmp, target)
    return sorted(clean)


def setup_status(env_path: Path | str | None = None,
                 cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Booleans only — never key values."""
    target = Path(env_path) if env_path else ENV_PATH
    present: dict[str, bool] = {name: False for name in ALLOWED_ENV_KEYS}
    if target.exists():
        for line in target.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.match(r"^\s*([A-Z0-9_]+)\s*=\s*(\S+)", line)
            if match and match.group(1) in present and match.group(2):
                present[match.group(1)] = True
    cfg = cfg if cfg is not None else load_config()
    weather = cfg.get("weather", {})
    return {
        "keys_present": present,
        "any_key_present": any(present.values()),
        "location": {"city": weather.get("city"), "timezone": weather.get("timezone")},
        "voice_enrollment": "/#sv-enroll-card",
        "complete": bool(present["GROQ_API_KEY"]),
    }


def apply_setup(
    payload: dict[str, Any],
    *,
    env_path: Path | str | None = None,
    update_config_fn: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Validate + persist a setup payload. Response never contains key values."""
    normalized = validate_setup_payload(payload)
    saved_keys = write_env_keys(normalized["keys"], env_path)
    location_saved = False
    if normalized["location"]:
        if update_config_fn is None:
            from core.config import update_config as update_config_fn  # type: ignore
        update_config_fn({"weather": normalized["location"]})
        location_saved = True
    return {
        "ok": True,
        "saved_keys": saved_keys,
        "location_saved": location_saved,
        "message": ("Saved locally to .env (values are never shown again)."
                    if saved_keys else "No keys were provided; nothing written."),
        "status": setup_status(env_path),
    }
