"""JET Brick 3 unified personality engine: one JET identity with JARVIS, FRIDAY, and EDITH modes."""

from __future__ import annotations

import json
import re
import time
from typing import Any

JET_MODES = ("jarvis", "friday", "edith")
SETTING_PERSONALITY_MODES = ("auto", "jarvis", "friday", "edith")

_SERIOUS_OR_URGENT_RE = re.compile(
    r"\b(error|fail(?:ed|ure)?|crash(?:ed)?|broken|bug|urgent|emergency|warning|"
    r"security|password|otp|token|secret|key|lock\s*pc|delete|confirm|diagnostic|"
    r"health\s*check|bank|payment|medical|hospital|doctor|legal|court|critical)\b",
    re.I,
)

_DIAGNOSTICS_INTENT_RE = re.compile(
    r"^(?:jet\s+)?(?:run\s+)?(?:system\s+|self\s+|edith\s+)?(?:diagnostics?|self[- ]?test|health\s*check)\s*$",
    re.I,
)

_MODE_SERIOUS_RE = re.compile(
    r"^(?:jet\s+)?(?:please\s+)?(?:be\s+serious|serious\s+mode|switch\s+to\s+jarvis|jarvis\s+mode|no\s+jokes)\s*[.!?]*$",
    re.I,
)

_MODE_LIGHT_RE = re.compile(
    r"^(?:jet\s+)?(?:please\s+)?(?:lighten\s+up|be\s+funny|joke\s+mode|switch\s+to\s+friday|friday\s+mode|relax\s+a\s+bit)\s*[.!?]*$",
    re.I,
)

_HUMOUR_NEGATIVE_RE = re.compile(
    r"\b(not\s+funny|unfunny|stop\s+jok(?:ing|es)|no\s+more\s+jokes|wasn'?t\s+funny|"
    r"too\s+many\s+jokes|drop\s+the\s+humour|drop\s+the\s+humor|bad\s+joke|annoying)\b",
    re.I,
)

_TASK_RE = re.compile(
    r"\b(open|close|launch|start|quit|exit|kill|search|find|create|make|write|read|edit|delete|"
    r"send|remind|set|play|pause|type|press|download|install|lock|switch|move|go to|focus|"
    r"screenshot|volume|diagnostics?|briefing|news|calculate|convert|translate|summari[sz]e|"
    r"list|show me|check|fetch|look up)\b",
    re.I,
)
_CASUAL_RE = re.compile(
    r"\b(hi|hello|hey|yo|how are you|how'?s it going|i'?m (?:tired|bored|happy|sad|hungry|sleepy)|"
    r"i feel|feeling|weather|good morning|good evening|good night|thanks|thank you|nice|great|"
    r"what do you think|tell me a joke|joke|funny|chat|talk|bored|tired)\b",
    re.I,
)


def is_casual_exchange(user_text: str) -> bool:
    """Casual/non-task chat: FRIDAY is the default flavour here (V3.1)."""
    text = str(user_text or "").strip()
    if not text or is_serious_or_urgent_context(text):
        return False
    if _CASUAL_RE.search(text):
        return True
    # Short non-task utterances / open questions are conversation, not task chains.
    return not _TASK_RE.search(text)


_HUMOUR_POSITIVE_RE = re.compile(
    r"\b(haha+|hehe+|lol+|lmao|good\s+one|nice\s+one|that'?s\s+funny|that\s+was\s+funny|hilarious|clever)\b",
    re.I,
)


def detect_mode_command(text: str) -> str | None:
    """Detect explicit personality mode switches or diagnostics commands."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if _DIAGNOSTICS_INTENT_RE.match(cleaned):
        return "edith"
    if _MODE_SERIOUS_RE.match(cleaned):
        return "jarvis"
    if _MODE_LIGHT_RE.match(cleaned):
        return "friday"
    return None


def detect_humour_feedback(text: str) -> str | None:
    """Detect explicit user warmth or rejection of humour."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    if _HUMOUR_NEGATIVE_RE.search(cleaned):
        return "negative"
    if _HUMOUR_POSITIVE_RE.search(cleaned):
        return "positive"
    return None


def get_humour_feedback(memory: Any | None) -> dict[str, Any]:
    """Load persisted humour adaptation state from SQLite system_state."""
    default = {
        "cooldown_multiplier": 1.0,
        "negative_count": 0,
        "positive_count": 0,
        "consecutive_ignored": 0,
        "exchanges_since_joke": 3,
        "last_updated_ts": 0.0,
        "last_reply_had_joke": False,
        "last_reason": "",
    }
    if memory is None:
        return dict(default)
    try:
        stored = memory.get_state("humour_feedback", None)
        if isinstance(stored, str) and stored.strip():
            stored = json.loads(stored)
        if not isinstance(stored, dict):
            return dict(default)
        out = dict(default)
        out.update(stored)
        mult = max(1.0, min(2.0, float(out.get("cooldown_multiplier", 1.0) or 1.0)))
        # V3.1: cooldown decays back toward 1.0 (half-life ~6h) so one flat joke
        # never silences FRIDAY for later sessions.
        last_ts = float(out.get("last_updated_ts", 0) or 0)
        if last_ts and mult > 1.0:
            age_h = max(0.0, (time.time() - last_ts) / 3600.0)
            mult = 1.0 + (mult - 1.0) * (0.5 ** (age_h / 6.0))
        out["cooldown_multiplier"] = round(max(1.0, mult), 3)
        out["exchanges_since_joke"] = max(0, int(out.get("exchanges_since_joke", 5) or 0))
        out["consecutive_ignored"] = max(0, int(out.get("consecutive_ignored", 0) or 0))
        return out
    except Exception:
        return dict(default)


def save_humour_feedback(memory: Any | None, state: dict[str, Any]) -> dict[str, Any]:
    if memory is not None:
        try:
            memory.set_state("humour_feedback", json.dumps(state))
        except Exception:
            pass
    return state


def record_humour_feedback(
    memory: Any | None,
    kind: str,
    reason: str = "",
) -> dict[str, Any]:
    """Adjust humour cooldown multiplier in persistent memory based on user feedback."""
    state = get_humour_feedback(memory)
    if kind == "negative":
        state["negative_count"] = int(state.get("negative_count", 0)) + 1
        state["cooldown_multiplier"] = round(min(2.0, float(state.get("cooldown_multiplier", 1.0)) * 1.4), 2)
        state["consecutive_ignored"] = 0
        state["exchanges_since_joke"] = 0
        state["last_reply_had_joke"] = False
        state["last_reason"] = reason or "user corrected humour"
    elif kind == "ignored":
        state["consecutive_ignored"] = int(state.get("consecutive_ignored", 0)) + 1
        if state["consecutive_ignored"] >= 2:
            state["cooldown_multiplier"] = round(min(1.6, float(state.get("cooldown_multiplier", 1.0)) * 1.15), 2)
        state["last_reply_had_joke"] = False
        state["last_reason"] = reason or "joke ignored"
    elif kind == "positive":
        state["positive_count"] = int(state.get("positive_count", 0)) + 1
        state["consecutive_ignored"] = 0
        state["cooldown_multiplier"] = round(max(1.0, float(state.get("cooldown_multiplier", 1.0)) * 0.85), 2)
        state["last_reply_had_joke"] = False
        state["last_reason"] = reason or "user laughed"
    elif kind == "joke_told":
        state["exchanges_since_joke"] = 0
        state["last_reply_had_joke"] = True
        state["last_reason"] = reason or "contextual light line used"
    elif kind == "normal_turn":
        state["exchanges_since_joke"] = int(state.get("exchanges_since_joke", 0)) + 1
        if state.get("last_reply_had_joke"):
            # Previous turn had a light remark and user didn't laugh -> mild cooldown tracking
            state["consecutive_ignored"] = int(state.get("consecutive_ignored", 0)) + 1
            if state["consecutive_ignored"] >= 2:
                state["cooldown_multiplier"] = round(min(1.6, float(state.get("cooldown_multiplier", 1.0)) * 1.1), 2)
        state["last_reply_had_joke"] = False

    state["last_updated_ts"] = time.time()
    save_humour_feedback(memory, state)
    if memory is not None and kind in ("negative", "ignored", "positive"):
        try:
            memory.log_action(
                "humour_feedback",
                {"kind": kind, "reason": state["last_reason"]},
                {
                    "cooldown_multiplier": state["cooldown_multiplier"],
                    "negative_count": state["negative_count"],
                    "consecutive_ignored": state["consecutive_ignored"],
                },
                success=True,
                source="personality",
            )
        except Exception:
            pass
    return state


def prime_humour(memory: Any | None) -> dict[str, Any]:
    """'lighten up': next reply must visibly lighten - clear spacing/cooldown."""
    state = get_humour_feedback(memory)
    state["exchanges_since_joke"] = 99
    state["cooldown_multiplier"] = 1.0
    state["consecutive_ignored"] = 0
    state["last_updated_ts"] = time.time()
    return save_humour_feedback(memory, state)


def is_serious_or_urgent_context(
    user_text: str,
    *,
    has_error: bool = False,
    needs_confirmation: bool = False,
) -> bool:
    if has_error or needs_confirmation:
        return True
    return bool(_SERIOUS_OR_URGENT_RE.search(str(user_text or "")))


def resolve_personality_settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    cfg = cfg or {}
    ps = cfg.get("personality_settings")
    legacy_tone = str(cfg.get("personality", "formal")).strip().lower()
    defaults = {
        "mode": "auto" if legacy_tone != "casual" else "friday",
        "humour": 55 if legacy_tone != "casual" else 75,
        "formality": 70 if legacy_tone != "casual" else 30,
        "proactive_suggestions": True,
    }
    if not isinstance(ps, dict):
        return defaults
    mode = str(ps.get("mode", defaults["mode"])).strip().lower()
    if mode not in SETTING_PERSONALITY_MODES:
        mode = defaults["mode"]
    try:
        humour = max(0, min(100, int(ps.get("humour", defaults["humour"]))))
    except (TypeError, ValueError):
        humour = defaults["humour"]
    try:
        formality = max(0, min(100, int(ps.get("formality", defaults["formality"]))))
    except (TypeError, ValueError):
        formality = defaults["formality"]
    proactive = bool(ps.get("proactive_suggestions", defaults["proactive_suggestions"]))
    return {
        "mode": mode,
        "humour": humour,
        "formality": formality,
        "proactive_suggestions": proactive,
    }


def select_effective_mode(
    user_text: str,
    cfg: dict[str, Any] | None = None,
    memory: Any | None = None,
    session_context: Any | None = None,
    *,
    has_error: bool = False,
    needs_confirmation: bool = False,
) -> tuple[str, dict[str, Any]]:
    """
    Determine which JET context mode (jarvis / friday / edith) governs this turn.
    Strict safety: FRIDAY / humour is NEVER enabled on errors, urgency, confirmations, or diagnostics.
    """
    ps = resolve_personality_settings(cfg)
    feedback = get_humour_feedback(memory)
    cooldown_mult = float(feedback.get("cooldown_multiplier", 1.0))
    exchanges_since_joke = int(feedback.get("exchanges_since_joke", 5))
    required_gap = max(1, int(round(2 * cooldown_mult))) if ps["humour"] < 80 else max(1, int(round(1 * cooldown_mult)))
    casual = is_casual_exchange(user_text)

    session_mode = str(getattr(session_context, "personality_override", "") or "").strip().lower()
    configured_mode = session_mode if session_mode in JET_MODES else ps["mode"]

    serious_ctx = is_serious_or_urgent_context(
        user_text,
        has_error=has_error,
        needs_confirmation=needs_confirmation,
    )

    if has_error:
        return "edith", {
            "humour": 0,
            "formality": max(60, ps["formality"]),
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": False,
            "mode_source": "auto_error",
            "reason": "Error or failure context forces EDITH honest recovery mode with zero humour.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    if detect_mode_command(user_text) == "edith" or configured_mode == "edith":
        return "edith", {
            "humour": 0,
            "formality": max(65, ps["formality"]),
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": False,
            "mode_source": "diagnostics",
            "reason": "EDITH guardian verification mode active; zero humour.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    if serious_ctx or needs_confirmation:
        return "jarvis", {
            "humour": 0,
            "formality": max(70, ps["formality"]),
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": False,
            "mode_source": "serious_context",
            "reason": "Serious, security, or confirmation context blocks humour.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    if configured_mode == "jarvis" or ps["humour"] <= 15:
        return "jarvis", {
            "humour": 0 if configured_mode == "jarvis" else ps["humour"],
            "formality": ps["formality"],
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": False,
            "mode_source": "session_or_setting_jarvis",
            "reason": "Serious JARVIS mode active.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    if configured_mode == "friday":
        can_joke = ps["humour"] >= 20 and (session_mode == "friday" or exchanges_since_joke >= max(1, required_gap - 1))
        return "friday", {
            "humour": ps["humour"],
            "formality": min(ps["formality"], 55) if session_mode == "friday" else ps["formality"],
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": can_joke,
            "mode_source": "friday_selected",
            "reason": "FRIDAY warmth mode active.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    # V3.1 auto: FRIDAY is the default flavour in casual exchanges; a light
    # remark is due roughly every 3rd casual exchange (gap of 2 normal turns).
    if casual and ps["humour"] >= 25:
        return "friday", {
            "humour": ps["humour"],
            "formality": min(ps["formality"], 60),
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": ps["humour"] >= 35 and exchanges_since_joke >= required_gap,
            "mode_source": "auto_casual_friday",
            "reason": "Casual exchange: FRIDAY warmth is the default flavour.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }
    if ps["humour"] >= 35 and exchanges_since_joke >= required_gap + 1:
        return "friday", {
            "humour": ps["humour"],
            "formality": ps["formality"],
            "proactive_suggestions": ps["proactive_suggestions"],
            "allow_joke": True,
            "mode_source": "auto_warmth",
            "reason": "Auto switched to FRIDAY light touch after sufficient spacing.",
            "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
            "cooldown_multiplier": cooldown_mult,
        }

    return "jarvis", {
        "humour": ps["humour"],
        "formality": ps["formality"],
        "proactive_suggestions": ps["proactive_suggestions"],
        "allow_joke": False,
        "mode_source": "auto_default",
        "reason": "Auto default JARVIS mode.",
        "required_joke_gap": required_gap,
            "exchanges_since_joke": exchanges_since_joke,
            "casual": casual,
        "cooldown_multiplier": cooldown_mult,
    }


def build_static_identity_prefix() -> str:
    """
    Static cache-friendly identity & behavior specification shared identically across all LLM providers.
    """
    return (
        "You are JET, a single intelligent Windows desktop AI assistant with three internal context modes:\n"
        "- JARVIS (default): composed formal butler, calm, precise, answers first, anticipates the logical next step.\n"
        "- FRIDAY (warmth/humour): the default flavour in casual conversation; dry situational wit or light observational remark when the turn directive allows it; NEVER during errors, urgency, security checks, or serious topics; never mean or random.\n"
        "- EDITH (guardian/tester): strict post-action verifier; reports exact causes, failures, and fixes honestly.\n\n"
        "Core execution & truth rules:\n"
        "1. Answer directly with fetched data; NEVER use open_url as a substitute for answering a question unless explicitly asked to open a webpage.\n"
        "2. Use ONLY whitelisted tools. Resolve references ('the first one', 'that file', 'close it', 'all of them', 'the YouTube tab', 'the other tab', pending title/slot) from session context. To open two sites, call open_url once per site (parallel). A tracked tab exists even when it is not the foreground tab: use switch_tab, never claim it is not open.\n"
        "3. State exact as-of times for live data. Verify tool results honestly; never fabricate numbers, files, or tool outcomes. If beyond tools, state what is missing and the closest alternative in one sentence.\n"
        "4. Spoken output style: keep replies 1 to 3 crisp sentences unless detail is requested; NO markdown syntax (no asterisks, hashes, backticks, bullet symbols, or tables); write numbers naturally for speech."
    )


def build_mode_directive(
    effective_mode: str,
    meta: dict[str, Any],
    address_style: str = "sir",
    *,
    has_tool_error: bool = False,
) -> str:
    """Short dynamic per-turn directive telling any provider how JET should respond this turn."""
    formality = int(meta.get("formality", 70))
    humour = int(meta.get("humour", 55))
    allow_joke = bool(meta.get("allow_joke", False)) and not has_tool_error
    proactive = bool(meta.get("proactive_suggestions", True))
    mode_upper = effective_mode.upper()

    tone_desc = (
        "very formal butler phrasing" if formality >= 70
        else ("balanced polite composure" if formality >= 40 else "relaxed conversational tone")
    )
    humour_desc = (
        "FRIDAY light remark DUE this turn: answer first, then include exactly ONE brief dry situational remark "
        "(tone examples, do not copy verbatim: weather -> 'Light jacket weather, sir. Nagpur is showing off again.'; "
        "late-night work -> 'Burning the midnight oil, sir. Shall I dim myself in solidarity?'; "
        "fast task -> 'Done. I do try to keep up with you.'). Keep it short, warm, never at the user's expense."
        if allow_joke and humour >= 25
        else ("Warm FRIDAY tone, but no joke this turn (spacing). Stay friendly and brief."
              if effective_mode == "friday" else "ZERO jokes or humour on this turn. Stay composed and direct.")
    )
    suggestion_rule = (
        "Add one brief practical suggestion only if genuinely useful."
        if proactive
        else "Do not add proactive suggestions."
    )
    error_note = " A tool failed this turn: focus strictly on cause and practical fix with EDITH honesty." if has_tool_error else ""
    return (
        f"Active JET Mode: {mode_upper} | Address user as: '{address_style}' | "
        f"Formality: {formality}/100 ({tone_desc}) | Humour level: {humour}/100.\n"
        f"{humour_desc} {suggestion_rule}{error_note}"
    )


def format_spoken_reply(text: str) -> str:
    """Sanitize LLM output so spoken TTS replies have zero markdown artifacts and crisp phrasing."""
    out = str(text or "").strip()
    if not out:
        return ""
    # Strip <think>...</think> reasoning blocks if any open model emitted them
    out = re.sub(r"<think>[\s\S]*?</think>", "", out, flags=re.I).strip()
    # Convert markdown links [label](url) -> label
    out = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1", out)
    # Remove headings / bold / italic / inline code / blockquotes
    out = re.sub(r"^\s{0,3}#{1,6}\s+", "", out, flags=re.M)
    out = re.sub(r"```[\s\S]*?```", "", out)
    out = out.replace("**", "").replace("__", "").replace("`", "")
    out = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", out)
    # Clean markdown bullet lists and table pipes for natural speech
    lines: list[str] = []
    for raw_line in out.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if set(line) <= set("|-: "):
            continue
        line = re.sub(r"^\s*[-*•]+\s+", "", line)
        if "|" in line:
            cells = [c.strip() for c in line.strip("|").split("|") if c.strip()]
            if cells:
                line = ", ".join(cells)
        lines.append(line)
    cleaned = " ".join(lines)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned
