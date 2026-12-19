"""Brick 7 screen understanding: local-first screenshot + OCR, guarded vision.

Privacy contract (non-negotiable, see learning.md):
- Capture and OCR happen locally. ``read_screen`` never sends an image anywhere.
- ``describe_screen`` may send the image to a vision model ONLY after explicit
  user confirmation, and only to a provider on the image allow-list, which
  defaults to Groq alone. Gemini/OpenRouter never receive screen images unless
  the user explicitly adds them under ``screen.allow_image_providers``.
- No vision model is assumed: unless ``screen.vision_model`` (or
  ``providers.groq.vision_model``) is configured, description falls back to a
  local OCR summary and says so honestly.
- Sensitive content (password / banking / OTP / secret-key cues, card-like
  digit runs) blocks vision and withholds OCR text until the user confirms
  that specific sensitive read. OCR text that is returned is redacted first.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import io
import re
from typing import Any, Callable

from core.config import get_groq_api_key, load_config

MAX_OCR_CHARS = 4000
MAX_IMAGE_WIDTH = 1280  # downscale before OCR/vision: RAM + token guard (8 GB laptop)

PRIVACY_WARNING = (
    "Privacy: JET will capture your screen. Reading text (OCR) stays on this PC. "
    "Describing the screen may send the screenshot image to the configured vision "
    "provider (Groq by default; never Gemini/OpenRouter unless you explicitly "
    "allow it in config). Sensitive content such as passwords or banking screens "
    "is blocked unless you confirm that specific read."
)

# Category -> keyword cues. Matched terms are reported by category only; the
# surrounding screen text is never echoed back in a refusal.
_SENSITIVE_CUES: dict[str, tuple[str, ...]] = {
    "password": (
        "password", "passcode", "enter your pin", "your pin", "sign in",
        "log in", "login", "forgot password", "current password",
        "new password", "confirm password",
    ),
    "banking": (
        "bank", "account balance", "available balance", "iban", "ifsc",
        "routing number", "account number", "credit card", "debit card",
        "card number", "cvv", "expiry date", "net banking", "upi pin",
        "transaction password",
    ),
    "one_time_code": (
        "one-time", "one time code", "otp", "verification code",
        "two-factor", "2fa", "authenticator code", "security code",
    ),
    "secret_key": (
        "private key", "secret key", "seed phrase", "recovery phrase",
        "api key", "access token", "bearer token",
    ),
}

_CARD_LIKE = re.compile(r"(?:\d[ -]?){13,19}\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_LONG_DIGITS = re.compile(r"\b\d{9,}\b")


@dataclass
class Screenshot:
    png_bytes: bytes
    width: int
    height: int
    source: str  # "mss" | "pil-imagegrab" | injected label
    monitor: int = 1


def detect_sensitive_content(text: str, window_title: str = "") -> dict[str, Any]:
    """Classify screen text/title for sensitive cues without echoing content."""
    haystack = f"{window_title}\n{text}".lower()
    categories: list[str] = []
    for category, cues in _SENSITIVE_CUES.items():
        if any(cue in haystack for cue in cues):
            categories.append(category)
    if _CARD_LIKE.search(str(text or "")):
        if "banking" not in categories:
            categories.append("banking")
    return {
        "sensitive": bool(categories),
        "categories": categories,
        "severity": "high" if categories else "none",
    }


def redact_sensitive_text(text: str) -> str:
    """Redact card-like runs, long digit runs, and emails before text leaves the PC."""
    out = _CARD_LIKE.sub("[redacted-number]", str(text or ""))
    out = _LONG_DIGITS.sub("[redacted-number]", out)
    out = _EMAIL.sub("[redacted-email]", out)
    return out


def _downscale_png(png_bytes: bytes, image_module: Any = None) -> tuple[bytes, int, int]:
    """Downscale to MAX_IMAGE_WIDTH when PIL is available; pass through otherwise."""
    if image_module is None:
        try:
            from PIL import Image as image_module  # type: ignore
        except ImportError:
            return png_bytes, 0, 0
    try:
        img = image_module.open(io.BytesIO(png_bytes))
        width, height = img.size
        if width <= MAX_IMAGE_WIDTH:
            return png_bytes, int(width), int(height)
        new_h = max(1, int(height * MAX_IMAGE_WIDTH / width))
        resized = img.resize((MAX_IMAGE_WIDTH, new_h))
        buf = io.BytesIO()
        resized.save(buf, format="PNG")
        return buf.getvalue(), MAX_IMAGE_WIDTH, new_h
    except Exception:
        return png_bytes, 0, 0


def capture_screenshot(
    monitor: int = 1,
    *,
    _mss_module: Any = None,
    _image_module: Any = None,
) -> Screenshot:
    """Capture one monitor to PNG bytes (mss preferred, PIL ImageGrab fallback).

    Raises RuntimeError with an honest install hint when neither backend exists.
    Modules are injectable so tests never touch a real display.
    """
    mss_mod = _mss_module
    if mss_mod is None:
        try:
            import mss as mss_mod  # type: ignore
        except ImportError:
            mss_mod = None
    if mss_mod is not None:
        with mss_mod.mss() as sct:
            monitors = sct.monitors
            idx = monitor if 0 <= monitor < len(monitors) else (1 if len(monitors) > 1 else 0)
            raw = sct.grab(monitors[idx])
            width, height = int(raw.size[0]), int(raw.size[1])
            tools = getattr(mss_mod, "tools", None)
            if tools is not None and hasattr(tools, "to_png"):
                png = tools.to_png(raw.rgb, raw.size)
            else:
                image_mod = _image_module
                if image_mod is None:
                    from PIL import Image as image_mod  # type: ignore
                img = image_mod.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                png = buf.getvalue()
        png, w, h = _downscale_png(png, _image_module)
        return Screenshot(png_bytes=png, width=w or width, height=h or height,
                          source="mss", monitor=idx)

    # PIL ImageGrab fallback (Windows/macOS; may be unavailable on Linux).
    image_mod = _image_module
    if image_mod is None:
        try:
            from PIL import Image as image_mod  # type: ignore
        except ImportError:
            image_mod = None
    grab = getattr(image_mod, "ImageGrab", None) if image_mod is not None else None
    if grab is None and image_mod is not None:
        try:
            from PIL import ImageGrab as grab  # type: ignore
        except ImportError:
            grab = None
    if grab is not None:
        img = grab.grab()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png, w, h = _downscale_png(buf.getvalue(), _image_module)
        return Screenshot(png_bytes=png, width=w or int(img.size[0]),
                          height=h or int(img.size[1]), source="pil-imagegrab", monitor=0)

    raise RuntimeError(
        "Screenshot capture unavailable: install 'mss' (and Pillow) in the JET "
        "venv, e.g. pip install mss Pillow. Nothing was captured."
    )


def ocr_image(
    png_bytes: bytes,
    *,
    _pytesseract_module: Any = None,
    _image_module: Any = None,
) -> dict[str, Any]:
    """Local OCR via pytesseract + Tesseract binary; honest when unavailable."""
    tess = _pytesseract_module
    if tess is None:
        try:
            import pytesseract as tess  # type: ignore
        except ImportError:
            return {
                "ok": False, "available": False, "text": "",
                "error": ("OCR unavailable: 'pytesseract' is not installed and/or the "
                          "Tesseract binary is missing. Install Tesseract OCR for Windows, "
                          "then: pip install pytesseract. No image left this PC."),
            }
    image_mod = _image_module
    if image_mod is None:
        try:
            from PIL import Image as image_mod  # type: ignore
        except ImportError:
            return {"ok": False, "available": False, "text": "",
                    "error": "OCR unavailable: Pillow is not installed (pip install Pillow)."}
    try:
        img = image_mod.open(io.BytesIO(png_bytes))
        text = str(tess.image_to_string(img) or "")
    except Exception as exc:  # includes TesseractNotFoundError
        return {"ok": False, "available": False, "text": "",
                "error": f"OCR failed locally: {exc}. No image left this PC."}
    cleaned = re.sub(r"[ \t]+", " ", text).strip()
    return {"ok": True, "available": True, "text": cleaned[:MAX_OCR_CHARS],
            "truncated": len(cleaned) > MAX_OCR_CHARS, "error": None}


def screen_capabilities(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Cheap availability report for diagnostics (no capture, no network)."""
    import importlib.util

    cfg = cfg if cfg is not None else load_config()
    return {
        "capture_backend": ("mss" if importlib.util.find_spec("mss")
                            else "pil" if importlib.util.find_spec("PIL") else None),
        "ocr_available": importlib.util.find_spec("pytesseract") is not None,
        "vision_provider": vision_provider_for(cfg),
        "vision_model_configured": bool(vision_model_for(cfg)),
        "image_allowlist": image_allowlist(cfg),
    }


def image_allowlist(cfg: dict[str, Any]) -> list[str]:
    """Providers allowed to receive screen images. Default: Groq only."""
    raw = (cfg.get("screen") or {}).get("allow_image_providers")
    if isinstance(raw, list) and raw:
        return [str(p).strip().lower() for p in raw if str(p).strip()]
    return ["groq"]


def vision_model_for(cfg: dict[str, Any]) -> str:
    screen_cfg = cfg.get("screen") or {}
    model = str(screen_cfg.get("vision_model") or "").strip()
    if not model:
        model = str(((cfg.get("providers") or {}).get("groq") or {}).get("vision_model") or "").strip()
    return model


def vision_provider_for(cfg: dict[str, Any]) -> str | None:
    """First provider in the configured router order that may receive images.

    Respects the existing provider router order/enabled flags, but image
    eligibility is stricter than text: only allow-listed providers qualify, so
    Gemini/OpenRouter are skipped by default even when they lead the order.
    """
    providers = cfg.get("providers") or {}
    order = providers.get("order") or ["groq", "gemini", "openrouter", "ollama"]
    allow = set(image_allowlist(cfg))
    for name in order:
        key = str(name).strip().lower()
        if key not in allow:
            continue
        if key == "ollama":
            continue  # local text model; no vision path wired, never pretend
        if not bool((providers.get(key) or {}).get("enabled", True)):
            continue
        return key
    return None


def _groq_vision_describe(png_bytes: bytes, question: str, model: str,
                          _client_factory: Callable[..., Any] | None = None) -> str:
    """Send the screenshot to the configured Groq vision model (confirm-gated by caller)."""
    api_key = get_groq_api_key()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY is not set in .env; vision description unavailable.")
    if _client_factory is not None:
        client = _client_factory(api_key=api_key)
    else:
        from groq import Groq  # guarded: only imported on the confirmed vision path

        client = Groq(api_key=api_key, timeout=30.0, max_retries=0)
    b64 = base64.b64encode(png_bytes).decode("ascii")
    prompt = (question or "Describe what is on this screen, concisely: the app/window, "
              "main content, and anything that needs attention. Do not transcribe "
              "passwords, codes, or financial numbers.")
    resp = client.chat.completions.create(
        model=model,
        max_tokens=500,
        messages=[{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }],
    )
    return str(resp.choices[0].message.content or "").strip()


def summarize_ocr_locally(text: str, window_title: str = "") -> str:
    """Deterministic local summary used when no vision model is configured."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return ("Local OCR found no readable text on screen. "
                "(No vision model is configured, so JET cannot describe images/layout.)")
    head = "; ".join(lines[:6])
    where = f" in '{window_title}'" if window_title else ""
    return (f"On screen{where}, local OCR reads: {head}"
            + (f" … ({len(lines)} text lines total)" if len(lines) > 6 else "")
            + ". (Local OCR summary; no vision model configured, image stayed on this PC.)")


def _sensitive_refusal(sensitive: dict[str, Any]) -> dict[str, Any]:
    cats = ", ".join(sensitive.get("categories") or ["sensitive"])
    return {
        "ok": False,
        "verified": True,
        "needs_confirmation": True,
        "confirm_reason": (f"Screen appears to contain sensitive content ({cats}). "
                           "Confirm explicitly before JET reads/describes it."),
        "message": (f"I stopped, sir: the screen looks like it contains sensitive "
                    f"content ({cats}). I have not sent the image anywhere and I am "
                    f"withholding the text. Confirm explicitly if you want me to proceed."),
        "data": {"sensitive": True, "categories": sensitive.get("categories", []),
                 "image_sent": False, "text_withheld": True},
    }


def read_screen(
    *,
    confirmed: bool = False,
    confirm_sensitive: bool = False,
    window_title: str = "",
    capture_fn: Callable[[], Screenshot] | None = None,
    ocr_fn: Callable[[bytes], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Capture + local OCR. Image never leaves the PC; text is redacted."""
    if not confirmed:
        return {"ok": False, "verified": True, "needs_confirmation": True,
                "confirm_reason": PRIVACY_WARNING,
                "message": "Screen reading needs your confirmation first, sir. " + PRIVACY_WARNING,
                "data": {"image_sent": False}}
    try:
        shot = (capture_fn or capture_screenshot)()
    except Exception as exc:
        return {"ok": False, "verified": False,
                "message": f"Screen capture failed: {exc}. Nothing was sent anywhere.",
                "data": {"image_sent": False}}
    ocr = (ocr_fn or ocr_image)(shot.png_bytes)
    if not ocr.get("ok"):
        return {"ok": False, "verified": False,
                "message": str(ocr.get("error") or "OCR unavailable."),
                "data": {"image_sent": False, "ocr_available": False,
                         "width": shot.width, "height": shot.height}}
    sensitive = detect_sensitive_content(ocr.get("text", ""), window_title)
    if sensitive["sensitive"] and not confirm_sensitive:
        return _sensitive_refusal(sensitive)
    text = redact_sensitive_text(ocr.get("text", ""))
    return {
        "ok": True, "verified": True,
        "message": (f"Read {len(text)} characters from the screen locally"
                    + (f" ({window_title})" if window_title else "")
                    + ". The image stayed on this PC."),
        "data": {"text": text, "image_sent": False, "ocr_available": True,
                 "width": shot.width, "height": shot.height,
                 "sensitive": sensitive["sensitive"],
                 "categories": sensitive["categories"]},
    }


def describe_screen(
    question: str = "",
    *,
    confirmed: bool = False,
    confirm_sensitive: bool = False,
    window_title: str = "",
    cfg: dict[str, Any] | None = None,
    capture_fn: Callable[[], Screenshot] | None = None,
    ocr_fn: Callable[[bytes], dict[str, Any]] | None = None,
    vision_fn: Callable[[bytes, str, str, str], str] | None = None,
) -> dict[str, Any]:
    """Describe the screen: confirmed vision when configured, else local OCR summary.

    ``vision_fn(png_bytes, question, provider, model)`` is injectable for tests.
    Sensitive screens are refused before any vision call unless
    ``confirm_sensitive`` is set by an explicit second confirmation.
    """
    if not confirmed:
        return {"ok": False, "verified": True, "needs_confirmation": True,
                "confirm_reason": PRIVACY_WARNING,
                "message": "Describing the screen needs your confirmation first, sir. " + PRIVACY_WARNING,
                "data": {"image_sent": False}}
    cfg = cfg if cfg is not None else load_config()
    try:
        shot = (capture_fn or capture_screenshot)()
    except Exception as exc:
        return {"ok": False, "verified": False,
                "message": f"Screen capture failed: {exc}. Nothing was sent anywhere.",
                "data": {"image_sent": False}}

    # Local OCR first: it is the sensitive-content guard and the fallback summary.
    ocr = (ocr_fn or ocr_image)(shot.png_bytes)
    ocr_text = str(ocr.get("text") or "") if ocr.get("ok") else ""
    sensitive = detect_sensitive_content(ocr_text, window_title)
    if sensitive["sensitive"] and not confirm_sensitive:
        return _sensitive_refusal(sensitive)

    provider = vision_provider_for(cfg)
    model = vision_model_for(cfg)
    if provider and model:
        try:
            if vision_fn is not None:
                description = vision_fn(shot.png_bytes, question, provider, model)
            elif provider == "groq":
                description = _groq_vision_describe(shot.png_bytes, question, model)
            else:
                # Allow-listed by explicit user config but no client wired: be honest
                # rather than silently routing the image somewhere unexpected.
                raise RuntimeError(
                    f"Provider '{provider}' is allow-listed for images but JET has no "
                    "vision client for it; falling back to local OCR.")
        except Exception as exc:
            local = summarize_ocr_locally(redact_sensitive_text(ocr_text), window_title)
            return {"ok": bool(ocr_text), "verified": bool(ocr_text),
                    "message": f"Vision description failed ({exc}). {local}",
                    "data": {"image_sent": False, "provider": provider, "model": model,
                             "method": "local_ocr_fallback",
                             "sensitive": sensitive["sensitive"]}}
        return {"ok": True, "verified": True, "message": description,
                "data": {"image_sent": True, "provider": provider, "model": model,
                         "method": "vision", "width": shot.width, "height": shot.height,
                         "sensitive": sensitive["sensitive"],
                         "categories": sensitive["categories"]}}

    if not ocr.get("ok"):
        return {"ok": False, "verified": False,
                "message": (str(ocr.get("error") or "OCR unavailable.")
                            + " No vision model is configured either "
                              "(set screen.vision_model in config.json to enable Groq vision)."),
                "data": {"image_sent": False, "method": "none",
                         "vision_model_configured": False}}
    local = summarize_ocr_locally(redact_sensitive_text(ocr_text), window_title)
    return {"ok": True, "verified": True, "message": local,
            "data": {"image_sent": False, "method": "local_ocr_summary",
                     "vision_model_configured": False,
                     "sensitive": sensitive["sensitive"],
                     "categories": sensitive["categories"]}}
