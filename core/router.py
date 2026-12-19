"""Request router: instant local rule commands first, else LLM brain (Groq -> Ollama)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
from typing import Any

from core.brain import ConfirmFn, EmitFn, run_brain
from core.context import SessionContext
from core.memory import MemoryStore
from core.tools import (
    bind_session_context,
    execute_tool,
    rule_adjust_volume,
    rule_close_app,
    rule_open_folder,
)

_CONTEXTUAL_OPEN_CLOSE_TOKENS = {
    "it",
    "that",
    "them",
    "this",
    "these",
    "those",
    "one",
    "ones",
    "first",
    "second",
    "third",
    "fourth",
    "fifth",
    "last",
    "recent",
    "latest",
    "previous",
    "prev",
    "all",
    "both",
    "everything",
    "tab",
    "tabs",
    "window",
    "windows",
    "file",
    "files",
    "doc",
    "docs",
    "document",
    "documents",
    "word",
    "pdf",
    "pdfs",
    "docx",
    "txt",
    "md",
    "resume",
    "resumes",
    "cv",
    "page",
    "site",
    "url",
    "with",
    "on",
    "to",
    "in",
    "from",
    "and",
    "or",
}


def _target_has_context_or_file_tokens(target: str) -> bool:
    """Return True if an open/close phrase involves coreference, ordinals, tabs, files, or URLs."""
    low = target.lower()
    if "." in low or "/" in low or "\\" in low:
        return True
    words = re.findall(r"[a-z0-9]+", low)
    if not words:
        return True
    return any(w in _CONTEXTUAL_OPEN_CLOSE_TOKENS for w in words)


@dataclass(frozen=True)
class RuleMatch:
    name: str
    args: dict[str, Any]
    confirm_required: bool = False


def match_rule(text: str, session_context: SessionContext | None = None) -> RuleMatch | None:
    """Match deterministic local rule commands without invoking any LLM."""
    cleaned = text.strip()
    if not cleaned:
        return None
    low = cleaned.lower()

    # 1. Stop / cancel (always active, even during pending questions)
    if re.match(r"^(?:stop|cancel|abort|halt|never\s*mind|be\s*quiet|shut\s*up)[.!]*$", low):
        return RuleMatch(name="stop", args={})

    # If JET is awaiting a direct answer to a pending question (e.g. document title), route straight to brain+context
    if session_context is not None and session_context.has_pending_question():
        return None

    # 2. Lock PC (requires confirmation)
    if re.match(r"^(?:please\s+)?lock\s+(?:the\s+|my\s+)?(?:pc|computer|workstation|screen)(?:\s+now)?[.!?]*$", low):
        return RuleMatch(name="lock_pc", args={}, confirm_required=True)

    # 3. Screenshot
    if re.match(r"^(?:please\s+)?(?:take\s+(?:a\s+)?)?screenshot(?:\s+now)?[.!?]*$", low):
        return RuleMatch(name="take_screenshot", args={})

    # 4. What time / date
    if re.match(
        r"^(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?(?:time|date)(?:\s+today|\s+now)?|what\s+time\s+is\s+it|tell\s+me\s+(?:the\s+)?(?:time|date)|current\s+(?:time|date)|(?:time|date)\s+please)[.!?]*$",
        low,
    ):
        return RuleMatch(name="get_time", args={})

    # 4b. Weather / forecast / AQI questions -> instant rule-routed get_weather (0 Groq calls)
    weather_blockers = (
        "search",
        "google",
        "open ",
        "launch",
        "news",
        "http://",
        "https://",
        "why ",
        "explain ",
        "write ",
        "poem",
        "haiku",
        "story",
        "essay",
        "song",
        "joke",
        "define ",
    )
    if not any(b in low for b in weather_blockers):
        is_weather_q = bool(
            re.search(
                r"\b(?:weather|forecast|air\s+quality|aqi|sunrise|sunset)\b"
                r"|\b(?:is\s+it\s+raining|will\s+it\s+rain|going\s+to\s+rain|rain\s+today|rain\s+tomorrow|carry\s+an\s+umbrella|need\s+an\s+umbrella)\b",
                low,
            )
            or re.match(
                r"^(?:so\s+|hey\s+|please\s+)?(?:what(?:'s|\s+is)\s+the\s+temp(?:erature)?|how\s+(?:hot|cold|warm)\s+is\s+it)\b",
                low,
            )
        )
        if is_weather_q and len(cleaned.split()) <= 18:
            city_args: dict[str, Any] = {}
            city_m = re.search(
                r"\b(?:in|for)\s+(?!the\s+city|my\s+city|this\s+area)([a-zA-Z][a-zA-Z\s,.-]{1,40}?)(?:\s+(?:today|tomorrow|right\s+now|now|this\s+week|please)\b|[?!.,]|$)",
                cleaned,
                flags=re.IGNORECASE,
            )
            if city_m:
                candidate = city_m.group(1).strip(" ,.?!")
                if candidate.lower() not in {"today", "tomorrow", "now", "the", "my", "outside"}:
                    city_args["city"] = candidate
            return RuleMatch(name="get_weather", args=city_args)

    # 5. System stats (CPU / RAM / battery)
    if re.match(
        r"^(?:(?:show|get|check)\s+)?(?:system\s+stats|system\s+status|cpu\s+usage|ram\s+usage|memory\s+usage|battery(?:\s+level|\s+status)?|cpu\s*(?:and|/|,)[\s\w]*ram[\s\w]*(?:battery)?)[.!?]*$",
        low,
    ):
        return RuleMatch(name="get_system_stats", args={})

    # 6. Volume commands: up / down / mute / unmute / set <n>
    if re.match(r"^(?:turn\s+)?volume\s+up(?:\s+please)?[.!]*$", low) or re.match(
        r"^(?:increase|raise)\s+(?:the\s+)?volume[.!]*$", low
    ):
        return RuleMatch(name="volume", args={"action": "up"})

    if re.match(r"^(?:turn\s+)?volume\s+down(?:\s+please)?[.!]*$", low) or re.match(
        r"^(?:decrease|lower)\s+(?:the\s+)?volume[.!]*$", low
    ):
        return RuleMatch(name="volume", args={"action": "down"})

    if re.match(r"^(?:mute(?:\s+(?:the\s+)?(?:volume|audio|sound))?|volume\s+mute)[.!]*$", low):
        return RuleMatch(name="volume", args={"action": "mute"})

    if re.match(r"^(?:unmute(?:\s+(?:the\s+)?(?:volume|audio|sound))?|volume\s+unmute)[.!]*$", low):
        return RuleMatch(name="volume", args={"action": "unmute"})

    vol_set = re.match(
        r"^(?:(?:set\s+)?volume\s+(?:to\s+|at\s+|set\s+)?|volume\s+set\s+)(\d{1,3})\s*%?[.!]*$",
        low,
    )
    if vol_set:
        return RuleMatch(name="volume", args={"action": "set", "level": int(vol_set.group(1))})

    # 7. Open folder downloads/documents/desktop/clips
    folder_m = re.match(
        r"^(?:please\s+)?open\s+(?:the\s+)?folder\s+(downloads|documents|desktop|clips)[.!]*$",
        low,
    ) or re.match(
        r"^(?:please\s+)?open\s+(?:my\s+|the\s+)?(downloads|documents|desktop|clips)(?:\s+folder)?[.!]*$",
        low,
    )
    if folder_m:
        return RuleMatch(name="open_folder", args={"folder": folder_m.group(1)})

    # 8. Search files for <name>
    files_m = re.match(
        r"^(?:please\s+)?(?:search|find)\s+files?\s+(?:for|named|called)\s+(.+?)[.!?]*$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if files_m:
        return RuleMatch(name="find_files", args={"query": files_m.group(1).strip()})

    # 9. Remind me in <n> minutes to <text>
    rem_m = re.match(
        r"^(?:please\s+)?remind\s+me\s+in\s+(\d+(?:\.\d+)?)\s*(?:minutes?|mins?)\s+(?:to\s+)?(.+?)[.!]*$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if rem_m:
        return RuleMatch(
            name="set_reminder",
            args={"minutes": float(rem_m.group(1)), "text": rem_m.group(2).strip()},
        )

    # 10. Note <text>
    note_m = re.match(
        r"^(?:please\s+)?(?:take\s+(?:a\s+)?note|note(?:\s+that|\s+down)?|save\s+note)[:\s]+(.+?)[.!]*$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if note_m:
        body = note_m.group(1).strip()
        title = body[:40].strip() or "Quick Note"
        return RuleMatch(name="create_note", args={"title": title, "body": body})

    # 10a. Brick 5 memory + routines (deterministic, 0 LLM calls; personal/local)
    if re.match(r"^(?:please\s+)?forget\s+(?:it|that)[.!]*$", low):
        return RuleMatch(name="stop", args={})
    recall_m = re.match(
        r"^(?:please\s+)?(?:what\s+do\s+you\s+remember|do\s+you\s+remember)"
        r"(?:\s+about)?\s*(.*?)[.!?]*$",
        cleaned, flags=re.IGNORECASE)
    if recall_m:
        return RuleMatch(name="recall_memory", args={"query": recall_m.group(1).strip()})
    if re.match(r"^(?:please\s+)?(?:what\s+have\s+you\s+learned|show\s+(?:me\s+)?your\s+memory)[.!?]*$", low):
        return RuleMatch(name="recall_memory", args={"query": ""})
    remember_m = re.match(
        r"^(?:please\s+)?remember\s+(?:that\s+|:)(.+?)[.!]*$",
        cleaned, flags=re.IGNORECASE) or re.match(
        r"^(?:please\s+)?remember\s+(my\s+.+?\s+is\s+.+?)[.!]*$",
        cleaned, flags=re.IGNORECASE)
    if remember_m:
        return RuleMatch(name="remember_fact", args={"content": remember_m.group(1).strip()})
    forget_m = re.match(
        r"^(?:please\s+)?forget\s+(?:about\s+|that\s+)?(.+?)[.!]*$",
        cleaned, flags=re.IGNORECASE)
    if forget_m and forget_m.group(1).strip().lower() not in ("it", "that"):
        return RuleMatch(name="forget_fact",
                         args={"query": forget_m.group(1).strip()},
                         confirm_required=True)
    approve_m = re.match(
        r"^(?:please\s+)?approve\s+(?:the\s+|my\s+)?(.+?)\s+routine[.!]*$",
        cleaned, flags=re.IGNORECASE) or re.match(
        r"^(?:please\s+)?approve\s+routine\s+(.+?)[.!]*$",
        cleaned, flags=re.IGNORECASE)
    if approve_m:
        return RuleMatch(name="approve_routine",
                         args={"name": approve_m.group(1).strip()},
                         confirm_required=True)
    run_routine_m = re.match(
        r"^(?:please\s+)?(?:run|start|do)\s+(?:the\s+|my\s+)?(.+?)\s+routine[.!]*$",
        cleaned, flags=re.IGNORECASE) or re.match(
        r"^(?:please\s+)?run\s+routine\s+(.+?)[.!]*$",
        cleaned, flags=re.IGNORECASE)
    if run_routine_m:
        return RuleMatch(name="run_routine", args={"name": run_routine_m.group(1).strip()})

    # 10b. V3.1 tab switching / targeted tab close (deterministic, 0 LLM calls)
    switch_m = re.match(
        r"^(?:please\s+)?(?:move|switch|go|jump|take me)\s+(?:to\s+)?(?:the\s+)?(.+?)\s+tab(?:\s+in\s+(brave|chrome|edge|firefox))?[.!?]*$",
        cleaned, flags=re.IGNORECASE)
    if switch_m:
        args = {"match": switch_m.group(1).strip()}
        if switch_m.group(2):
            args["browser"] = switch_m.group(2)
        return RuleMatch(name="switch_tab", args=args)
    if re.match(r"^(?:please\s+)?close\s+(?:the\s+)?tab[.!?]*$", low):
        return RuleMatch(name="close_tab", args={})
    close_tab_m = re.match(
        r"^(?:please\s+)?close\s+(?:the\s+)?(.+?)\s+tab(?:\s+in\s+(brave|chrome|edge|firefox))?[.!?]*$",
        cleaned, flags=re.IGNORECASE)
    if close_tab_m:
        args = {"target": close_tab_m.group(1).strip()}
        if close_tab_m.group(2):
            args["browser"] = close_tab_m.group(2)
        return RuleMatch(name="close_tab", args=args)
    # 11. Open <app> (strictly direct app names only; defer coreferences, ordinals, files, URLs to brain+context)
    open_m = re.match(
        r"^(?:please\s+)?(?:open|launch|start)\s+(?!https?://)(.+?)[.!]*$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if open_m:
        target = open_m.group(1).strip()
        if target and len(target.split()) <= 3 and not _target_has_context_or_file_tokens(target):
            return RuleMatch(name="open_app", args={"name": target})

    # 12. Close <app> (defer coreferences like 'close the tab', 'close all of them', 'close it' to brain+context)
    close_m = re.match(
        r"^(?:please\s+)?(?:close|quit|exit|kill)\s+(.+?)[.!]*$",
        cleaned,
        flags=re.IGNORECASE,
    )
    if close_m:
        target = close_m.group(1).strip()
        if target and len(target.split()) <= 3 and not _target_has_context_or_file_tokens(target):
            return RuleMatch(name="close_app", args={"name": target})

    return None


async def execute_rule(
    rule: RuleMatch,
    memory: MemoryStore,
    cancel_event: asyncio.Event,
    emit_event: EmitFn,
    request_confirmation: ConfirmFn,
    session_context: SessionContext | None = None,
    user_text: str = "",
) -> dict[str, Any]:
    """Execute a matched local rule command with confirmation, verification, and logging."""
    if rule.name == "stop":
        return {"ok": True, "reply": "Stopped.", "route": "rule", "tool": "stop"}

    await emit_event(
        {
            "type": "step",
            "step_num": 1,
            "max_steps": 1,
            "tool": rule.name,
            "status": "running",
            "detail": f"Rule command: {rule.name}",
        }
    )
    await emit_event({"type": "state", "state": "executing", "step": f"Running {rule.name}...", "progress": 0.5})

    if rule.confirm_required:
        approved = await request_confirmation(rule.name, rule.args)
        if cancel_event.is_set():
            return {"ok": False, "cancelled": True, "reply": "Stopped.", "route": "rule", "tool": rule.name}
        if not approved:
            res = {"ok": False, "verified": True, "message": f"Cancelled {rule.name} as requested."}
            memory.log_action(rule.name, rule.args, res, success=False, source="rule")
            await emit_event(
                {"type": "step", "step_num": 1, "max_steps": 1, "tool": rule.name, "status": "failed", "detail": res["message"]}
            )
            return {"ok": False, "reply": res["message"], "route": "rule", "tool": rule.name, "data": res}

    if rule.name == "volume":
        res = await asyncio.to_thread(
            rule_adjust_volume,
            rule.args["action"],
            memory,
            rule.args.get("level"),
        )
    elif rule.name == "close_app":
        res = await asyncio.to_thread(rule_close_app, rule.args["name"], memory)
        if not res.get("ok") and res.get("needs_confirmation"):
            approved = await request_confirmation("close_app", {**rule.args, "reason": res.get("confirm_reason", "May have unsaved work")})
            if approved:
                from core.windows_ctrl import close_apps_gracefully

                res = await asyncio.to_thread(close_apps_gracefully, [rule.args["name"]], False, True)
        elif res.get("needs_force_confirmation"):
            approved = await request_confirmation("close_app (force)", {**rule.args, "still_running": res.get("still_running", [])})
            if approved:
                from core.windows_ctrl import close_apps_gracefully

                res = await asyncio.to_thread(close_apps_gracefully, [rule.args["name"]], True, True)
    elif rule.name == "open_folder":
        res = await asyncio.to_thread(rule_open_folder, rule.args["folder"], memory)
    else:
        res = await asyncio.to_thread(execute_tool, rule.name, rule.args, memory, "rule")

    # Format concise response for find_files rule
    reply = str(res.get("message") or "").strip() or f"Completed {rule.name}."
    if rule.name == "find_files" and res.get("ok"):
        matches = (res.get("data") or {}).get("matches") or []
        if matches:
            top = ", ".join(f"{i + 1}. {m['name']}" for i, m in enumerate(matches[:5]))
            extra = f" (and {len(matches) - 5} more)" if len(matches) > 5 else ""
            reply = f"Found {len(matches)} file(s): {top}{extra}."

    if session_context is not None:
        mapped_tool = "set_volume" if rule.name == "volume" else ("open_file" if rule.name == "open_folder" else rule.name)
        session_context.record_tool_execution(mapped_tool, rule.args, res)
        session_context.update_from_turn(user_text or rule.name, reply, tools_called=[mapped_tool])

    await emit_event(
        {
            "type": "step",
            "step_num": 1,
            "max_steps": 1,
            "tool": rule.name,
            "status": "done" if res.get("ok") else "failed",
            "detail": reply,
        }
    )

    return {
        "ok": bool(res.get("ok")),
        "reply": reply,
        "route": "rule",
        "tool": rule.name,
        "data": res,
    }


async def handle_request(
    user_text: str,
    memory: MemoryStore,
    cancel_event: asyncio.Event,
    emit_event: EmitFn,
    request_confirmation: ConfirmFn,
    session_context: SessionContext | None = None,
) -> dict[str, Any]:
    from core.personality import detect_mode_command, get_humour_feedback, prime_humour, record_humour_feedback

    mode_cmd = detect_mode_command(user_text)
    if mode_cmd in ("jarvis", "friday"):
        if session_context is not None:
            session_context.set_personality_override(mode_cmd)
        fb_state = get_humour_feedback(memory)
        if mode_cmd == "friday":
            prime_humour(memory)  # next reply visibly lightens
        if mode_cmd == "jarvis" and fb_state.get("last_reply_had_joke"):
            record_humour_feedback(memory, "negative", reason="user switched to serious mode")
        memory.log_action(
            "personality_mode",
            {"command": user_text.strip(), "mode": mode_cmd},
            {"active_mode": mode_cmd},
            success=True,
            source="rule",
        )
        reply_txt = (
            "Understood, sir. Serious Jarvis mode engaged — zero humour until relaxed."
            if mode_cmd == "jarvis"
            else "Fair enough, sir. FRIDAY warmth engaged — I will keep any humour brief and relevant."
        )
        return {"ok": True, "route": "rule", "tool": "personality_mode", "mode": mode_cmd, "reply": reply_txt}

    if mode_cmd == "edith":
        await emit_event({"type": "state", "state": "executing", "step": "Running EDITH diagnostics...", "progress": 0.4})
        diag_res = await asyncio.to_thread(execute_tool, "run_diagnostics", {}, memory, "rule")
        await emit_event(
            {
                "type": "step",
                "step_num": 1,
                "max_steps": 1,
                "tool": "run_diagnostics",
                "status": "done" if diag_res.get("ok") else "failed",
                "detail": diag_res.get("message", ""),
            }
        )
        return {
            "ok": bool(diag_res.get("ok", True)),
            "route": "rule",
            "tool": "run_diagnostics",
            "mode": "edith",
            "reply": str(diag_res.get("message", "Diagnostics complete.")),
            "data": diag_res.get("data"),
        }

    """Route user request: local rule match first, else LLM brain (Groq -> Ollama) with SessionContext."""
    bind_session_context(session_context)
    if session_context is not None:
        session_context.record_user_mentions(user_text)

    rule = match_rule(user_text, session_context=session_context)
    if rule is not None:
        return await execute_rule(
            rule,
            memory,
            cancel_event,
            emit_event,
            request_confirmation,
            session_context=session_context,
            user_text=user_text,
        )

    brain_res = await run_brain(
        user_text=user_text,
        memory=memory,
        cancel_event=cancel_event,
        emit_event=emit_event,
        request_confirmation=request_confirmation,
        session_context=session_context,
    )
    return {
        "ok": brain_res.get("ok", False),
        "cancelled": brain_res.get("cancelled", False),
        "reply": brain_res.get("reply", ""),
        "route": brain_res.get("provider", "none"),
        "steps": brain_res.get("steps", 0),
    }
