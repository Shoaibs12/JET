"""JET Phase 1A FastAPI backend and WebSocket event server (127.0.0.1:8765)."""

from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime
import os
from pathlib import Path
import re
import socket
from typing import Any
import uuid

from core.config import (
    BASE_DIR,
    init_environment,
    load_config,
    update_config,
)

# Enforce thread caps and load .env before initializing ML/audio modules
init_environment()

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
import psutil  # noqa: E402
import uvicorn  # noqa: E402

from core.brain import (  # noqa: E402
    check_budget_warnings,
    check_providers_health,
    get_budget_snapshot,
    test_provider_connection,
    validate_groq_key_once,
    validate_openai_compat_provider_once,
)
from core.context import SessionContext  # noqa: E402
from core.memory import MemoryStore  # noqa: E402
from core.personality import resolve_personality_settings  # noqa: E402
from core.router import handle_request, match_rule  # noqa: E402
from core.speaker import OwnerVoiceVerifier  # noqa: E402
from core.tools import (  # noqa: E402
    bind_diagnostics_provider,
    collect_system_stats,
    execute_tool,
    get_system_mute_and_volume,
)
from core.voice import (  # noqa: E402
    is_local_stt_loaded,
    play_mp3_bytes_locally,
    stream_tts_sentences,
    synthesize_sentence_mp3,
    transcribe_audio,
)
from core.wake import CONVERSATION_EXIT_PHRASES, HandsFreeController  # noqa: E402

STATIC_DIR = BASE_DIR / "static"


class JetRuntime:
    """Holds shared backend state, WebSocket clients, active task, and confirmation futures."""

    def __init__(self) -> None:
        self.memory = MemoryStore()
        self.context = SessionContext()
        self.speaker = OwnerVoiceVerifier(self.memory)
        self.clients: set[WebSocket] = set()
        self.current_state: str = "idle"
        self.current_step: str = ""
        self.active_task: asyncio.Task[Any] | None = None
        self.cancel_event: asyncio.Event | None = None
        self.pending_confirms: dict[str, asyncio.Future[bool]] = {}
        self.greeting_status: dict[str, Any] = {"fired": False, "reason": "pending"}
        self._pending_greeting_payload: dict[str, Any] | None = None
        self._greeting_lock = asyncio.Lock()
        self._bg_tasks: list[asyncio.Task[Any]] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self.hands_free: HandsFreeController | None = None
        self._tts_playback_event = asyncio.Event()
        self._tts_playback_event.set()
        self.client_fps: float | None = None
        self.last_fps_ts: float = 0.0

    def get_fps_info(self) -> dict[str, Any]:
        cfg = load_config()
        stale = (self.last_fps_ts <= 0.0) or ((datetime.now().timestamp() - self.last_fps_ts) > 15.0)
        return {
            "fps": None if stale else self.client_fps,
            "last_fps": self.client_fps,
            "density": cfg.get("orb_density", "medium"),
            "connected_clients": len(self.clients),
        }

    def _build_diagnostics_snapshot(self) -> dict[str, Any]:
        """Thread-safe diagnostics snapshot consumed by EDITH run_diagnostics tool."""
        cfg = load_config()
        p_cfg = cfg.get("providers", {})
        groq_val = validate_groq_key_once(force=False)
        gem_val = validate_openai_compat_provider_once("gemini", force=False)
        or_val = validate_openai_compat_provider_once("openrouter", force=False)
        usage = get_budget_snapshot(self.memory)
        providers = {
            "groq": {**groq_val, "enabled": bool(p_cfg.get("groq", {}).get("enabled", True))},
            "gemini": {**gem_val, "enabled": bool(p_cfg.get("gemini", {}).get("enabled", True)), "privacy_locked": True},
            "openrouter": {**or_val, "enabled": bool(p_cfg.get("openrouter", {}).get("enabled", True)), "privacy_filter": bool(p_cfg.get("openrouter_privacy_filter", True))},
            "ollama": {"enabled": bool(p_cfg.get("ollama", {}).get("enabled", True)), "status": "configured offline fallback"},
        }
        if self.hands_free:
            wake_status = dict(self.hands_free.get_status())
            wake_engine = getattr(self.hands_free, "wake_engine", None)
            model_dir = getattr(wake_engine, "model_dir", None)
            model_ready = bool(getattr(wake_engine, "_model", None)) or bool(model_dir and Path(model_dir).exists())
            wake_status["model_ready"] = model_ready
            wake_status["running"] = bool(wake_status.get("stream_open"))
        else:
            wake_status = {"enabled": False, "running": False, "model_ready": False}
        return {
            "wake": wake_status,
            "speaker": self.speaker.get_status(),
            "providers": providers,
            "usage": usage,
            "fps": self.get_fps_info(),
        }

    def _hf_on_event(self, ev: dict[str, Any]) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.broadcast(ev), self._loop)

    def _hf_on_barge_in_stop(self) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.stop_current_task(listen_next=True), self._loop)

    def _hf_on_barge_in_wake(self, _phrase: str) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(self.stop_current_task(listen_next=True), self._loop)

    def _hf_on_command_wav(self, wav_bytes: bytes, duration_sec: float, in_conversation: bool) -> None:
        if self._loop and self._loop.is_running():
            asyncio.run_coroutine_threadsafe(
                self._handle_handsfree_command(wav_bytes, duration_sec, in_conversation),
                self._loop,
            )

    async def _handle_handsfree_command(
        self, wav_bytes: bytes, duration_sec: float, in_conversation: bool
    ) -> None:
        await self.broadcast({"type": "state", "state": "thinking", "step": "Transcribing command..."})
        stt = await asyncio.to_thread(transcribe_audio, wav_bytes, "handsfree.wav", self.memory, duration_sec)
        await self.broadcast({"type": "usage_updated", "usage": get_budget_snapshot(self.memory)})
        for warn_text in check_budget_warnings(self.memory):
            warn_msg = self.memory.add_message("assistant", warn_text, source="budget")
            await self.broadcast({"type": "transcript", "message": warn_msg})

        if not stt.get("ok") or not stt.get("text"):
            if not stt.get("ok"):
                err = stt.get("error") or "Speech transcription failed."
                err_msg = self.memory.add_message("assistant", err, source="stt")
                await self.broadcast({"type": "transcript", "message": err_msg})
            if self.hands_free:
                self.hands_free.mark_processing_done(cancelled=False, end_conversation=True)
            else:
                await self.broadcast({"type": "state", "state": "idle", "step": ""})
            return

        text = str(stt["text"]).strip()
        norm = re.sub(r"[^a-z'\s]", "", text.lower()).strip()
        if norm in ("stop", "jet stop", "okay", "ok", "enough", "that's enough", "thats enough"):
            # Natural interruption that was only "stop/okay/enough": wait quietly.
            if self.hands_free:
                self.hands_free.mark_processing_done(cancelled=False, end_conversation=False)
            return
        if in_conversation and norm in CONVERSATION_EXIT_PHRASES:
            msg = self.memory.add_message("user", text, source="handsfree")
            await self.broadcast({"type": "transcript", "message": msg})
            if self.hands_free:
                self.hands_free.mark_processing_done(cancelled=False, end_conversation=True)
            else:
                await self.broadcast({"type": "state", "state": "idle", "step": ""})
            return

        await self.process_user_text(text, speak=True, from_handsfree=True)

    async def broadcast(self, event: dict[str, Any]) -> None:
        if event.get("type") == "state":
            self.current_state = str(event.get("state", "idle"))
            self.current_step = str(event.get("step", ""))

        dead: list[WebSocket] = []
        for ws in list(self.clients):
            try:
                await ws.send_json(event)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def request_confirmation(self, tool_name: str, args: dict[str, Any]) -> bool:
        if not self.clients:
            # No UI connected to approve interactive confirmation
            return False

        confirm_id = uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self.pending_confirms[confirm_id] = fut

        if tool_name in ("read_screen", "describe_screen"):
            from core.screen import PRIVACY_WARNING

            reason = str((args or {}).get("reason") or "")
            prompt = (f"Confirm action: {tool_name.replace('_', ' ')}? {PRIVACY_WARNING}"
                      + (f" {reason}" if reason else ""))
        else:
            prompt = f"Confirm action: {tool_name.replace('_', ' ')}"
            if args:
                prompt += f" ({args})"
            prompt += "?"

        await self.broadcast(
            {
                "type": "confirm_request",
                "confirm_id": confirm_id,
                "tool": tool_name,
                "args": args,
                "prompt": prompt,
            }
        )
        try:
            return await asyncio.wait_for(fut, timeout=60.0)
        except asyncio.TimeoutError:
            return False
        finally:
            self.pending_confirms.pop(confirm_id, None)

    def resolve_confirmation(self, confirm_id: str, approved: bool) -> bool:
        fut = self.pending_confirms.get(confirm_id)
        if fut and not fut.done():
            fut.set_result(bool(approved))
            return True
        return False

    async def stop_current_task(self, listen_next: bool = False) -> None:
        if self.cancel_event:
            self.cancel_event.set()
        self._tts_playback_event.set()
        await self.broadcast({"type": "stop_audio"})
        for cid, fut in list(self.pending_confirms.items()):
            if not fut.done():
                fut.set_result(False)
            self.pending_confirms.pop(cid, None)
        if self.active_task and not self.active_task.done():
            self.active_task.cancel()
        if self.hands_free:
            self.hands_free.mark_processing_done(cancelled=not listen_next, listen_next=listen_next)
        else:
            await self.broadcast({"type": "state", "state": "listening" if listen_next else "idle", "step": "Listening..." if listen_next else "Stopped"})

    async def stream_speech(self, text: str, cancel_event: asyncio.Event) -> None:
        if not text.strip() or cancel_event.is_set():
            return
        muted, _ = await asyncio.to_thread(get_system_mute_and_volume)
        if muted:
            return

        if self.hands_free:
            self.hands_free.notify_activity(tts_active=True, spoken_text=text)

        utterance_id = uuid.uuid4().hex[:10]
        self._tts_playback_event.clear()
        total_mp3_bytes = 0
        await self.broadcast({"type": "state", "state": "speaking", "step": "Speaking..."})
        await self.broadcast({"type": "tts_start", "utterance_id": utterance_id, "text": text})
        try:
            async for idx, sentence, mp3_bytes in stream_tts_sentences(text, cancel_event=cancel_event):
                if cancel_event.is_set():
                    break
                total_mp3_bytes += len(mp3_bytes)
                b64 = base64.b64encode(mp3_bytes).decode("ascii")
                await self.broadcast(
                    {
                        "type": "tts_chunk",
                        "utterance_id": utterance_id,
                        "index": idx,
                        "sentence": sentence,
                        "audio_b64": b64,
                    }
                )
        except Exception as exc:
            await self.broadcast({"type": "state", "state": "error", "step": f"TTS error: {exc}"})
        finally:
            await self.broadcast({"type": "tts_end", "utterance_id": utterance_id})
            if self.clients and total_mp3_bytes > 0 and not cancel_event.is_set():
                est_sec = max(1.0, total_mp3_bytes / 4200.0) + 1.5
                try:
                    await asyncio.wait_for(self._tts_playback_event.wait(), timeout=est_sec)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            if self.hands_free:
                self.hands_free.notify_activity(tts_active=False)

    async def process_user_text(
        self, user_text: str, speak: bool = True, from_handsfree: bool = False
    ) -> dict[str, Any]:
        cleaned = user_text.strip()
        if not cleaned:
            return {"ok": False, "reply": "Empty input."}

        # Instant stop command bypasses queue and cancels active work
        rule = match_rule(cleaned, session_context=self.context)
        if rule and rule.name == "stop":
            self.memory.add_message("user", cleaned, source="rule")
            await self.broadcast(
                {"type": "transcript", "message": self.memory.get_recent_messages(1)[-1]}
            )
            await self.stop_current_task(listen_next=from_handsfree)
            reply_msg = self.memory.add_message("assistant", "Stopped.", source="rule")
            self.memory.log_action("stop", {}, {"message": "Stopped active task"}, success=True, source="rule")
            await self.broadcast({"type": "transcript", "message": reply_msg})
            return {"ok": True, "reply": "Stopped.", "route": "rule"}

        # Cancel any previous running request before starting a new one
        if self.active_task and not self.active_task.done():
            await self.stop_current_task(listen_next=False)
            try:
                await self.active_task
            except BaseException:
                pass

        cancel_event = asyncio.Event()
        self.cancel_event = cancel_event

        user_msg = self.memory.add_message("user", cleaned, source="handsfree" if from_handsfree else "chat")
        await self.broadcast({"type": "transcript", "message": user_msg})

        async def _run() -> dict[str, Any]:
            try:
                if self.hands_free:
                    self.hands_free.notify_activity(executing_active=True)
                await self.broadcast({"type": "state", "state": "thinking", "step": "Processing..."})
                res = await handle_request(
                    user_text=cleaned,
                    memory=self.memory,
                    cancel_event=cancel_event,
                    emit_event=self.broadcast,
                    request_confirmation=self.request_confirmation,
                    session_context=self.context,
                )
                if cancel_event.is_set() or res.get("cancelled"):
                    return {"ok": False, "cancelled": True, "reply": "Task stopped.", "route": res.get("route", "cancelled")}

                reply = str(res.get("reply", "")).strip() or "Task completed, sir."
                route_tag = str(res.get("route", "assistant"))
                reply_msg = self.memory.add_message("assistant", reply, source=route_tag)
                await self.broadcast({"type": "transcript", "message": reply_msg})
                await self.broadcast({"type": "usage_updated", "usage": get_budget_snapshot(self.memory)})
                for warn_text in check_budget_warnings(self.memory):
                    warn_msg = self.memory.add_message("assistant", warn_text, source="budget")
                    await self.broadcast({"type": "transcript", "message": warn_msg})

                if speak and self.clients and not cancel_event.is_set():
                    await self.stream_speech(reply, cancel_event)

                if not res.get("ok") and not res.get("cancelled") and res.get("route") == "none":
                    await self.broadcast({"type": "state", "state": "error", "step": reply[:80]})
                    await asyncio.sleep(1.5)

                if from_handsfree and self.hands_free and not cancel_event.is_set():
                    self.hands_free.mark_processing_done(cancelled=False, end_conversation=False)
                else:
                    if self.hands_free:
                        self.hands_free.notify_activity(executing_active=False)
                    await self.broadcast({"type": "state", "state": "idle", "step": ""})
                return res
            except asyncio.CancelledError:
                await self.broadcast({"type": "stop_audio"})
                if self.hands_free:
                    self.hands_free.mark_processing_done(cancelled=True)
                else:
                    await self.broadcast({"type": "state", "state": "idle", "step": "Cancelled"})
                return {"ok": False, "cancelled": True, "reply": "Stopped."}
            except Exception as exc:
                err_txt = f"Error: {exc}"
                err_msg = self.memory.add_message("assistant", err_txt, source="error")
                await self.broadcast({"type": "transcript", "message": err_msg})
                await self.broadcast({"type": "state", "state": "error", "step": err_txt[:80]})
                if self.hands_free:
                    self.hands_free.mark_processing_done(cancelled=True)
                return {"ok": False, "reply": err_txt}

        self.active_task = asyncio.create_task(_run())
        return await self.active_task

    async def deliver_pending_greeting_to_ws(self, ws: WebSocket) -> None:
        """If startup greeting hasn't been spoken to a browser yet, stream it to this newly connected UI."""
        async with self._greeting_lock:
            payload = self._pending_greeting_payload
            if not payload:
                return
            self._pending_greeting_payload = None

        text = payload["text"]
        if payload.get("muted"):
            return

        if self.hands_free:
            self.hands_free.notify_activity(tts_active=True)

        utterance_id = uuid.uuid4().hex[:10]
        self._tts_playback_event.clear()
        total_mp3_bytes = 0
        await self.broadcast({"type": "state", "state": "speaking", "step": "Startup briefing..."})
        await ws.send_json({"type": "tts_start", "utterance_id": utterance_id, "text": text})
        cancel_ev = asyncio.Event()
        try:
            async for idx, sentence, mp3_bytes in stream_tts_sentences(text, cancel_event=cancel_ev):
                total_mp3_bytes += len(mp3_bytes)
                b64 = base64.b64encode(mp3_bytes).decode("ascii")
                await ws.send_json(
                    {
                        "type": "tts_chunk",
                        "utterance_id": utterance_id,
                        "index": idx,
                        "sentence": sentence,
                        "audio_b64": b64,
                    }
                )
        except Exception:
            pass
        finally:
            try:
                await ws.send_json({"type": "tts_end", "utterance_id": utterance_id})
            except Exception:
                pass
            if total_mp3_bytes > 0:
                est_sec = max(1.0, total_mp3_bytes / 4200.0) + 1.5
                try:
                    await asyncio.wait_for(self._tts_playback_event.wait(), timeout=est_sec)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
            if self.hands_free:
                self.hands_free.notify_activity(tts_active=False)
            await self.broadcast({"type": "state", "state": "idle", "step": ""})


def _is_in_quiet_hours(now_dt: datetime, start_str: str, end_str: str) -> bool:
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
    except Exception:
        return False
    now_m = now_dt.hour * 60 + now_dt.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


def _check_network_ready() -> bool:
    for host in ("api.open-meteo.com", "api.groq.com", "speech.platform.bing.com"):
        try:
            with socket.create_connection((host, 443), timeout=2.0):
                return True
        except OSError:
            continue
    return False


async def _wait_for_audio_and_network(timeout_sec: float = 8.0) -> tuple[bool, bool]:
    deadline = asyncio.get_running_loop().time() + timeout_sec
    audio_ready = False
    net_ready = False
    while asyncio.get_running_loop().time() < deadline:
        if not audio_ready:
            _, vol = await asyncio.to_thread(get_system_mute_and_volume)
            audio_ready = vol is not None
        if not net_ready:
            net_ready = await asyncio.to_thread(_check_network_ready)
        if audio_ready and net_ready:
            return audio_ready, net_ready
        await asyncio.sleep(0.4)
    return audio_ready, net_ready


def _build_greeting_text(
    cfg: dict[str, Any],
    stats: dict[str, Any],
    pending_count: int,
    weather_summary: str = "",
) -> str:
    now = datetime.now()
    if now.hour < 12:
        salutation = "Good morning"
    elif now.hour < 17:
        salutation = "Good afternoon"
    else:
        salutation = "Good evening"

    g_cfg = cfg.get("greeting", {})
    address = g_cfg.get("address_style", "sir") or "sir"
    parts = [f"{salutation}, {address}. All systems online."]

    if g_cfg.get("briefing_enabled", True):
        if weather_summary:
            parts.append(weather_summary)
        bat = stats.get("battery")
        if bat:
            charge_note = " and charging" if bat.get("plugged_in") else ""
            parts.append(f"Battery is at {bat['percent']}%{charge_note}.")
        if pending_count > 0:
            noun = "reminder" if pending_count == 1 else "reminders"
            parts.append(f"You have {pending_count} pending {noun}.")
        else:
            parts.append("No pending reminders.")
        parts.append(
            f"CPU is at {stats.get('cpu_percent', 0)} percent and memory is at {stats.get('ram_percent', 0)} percent."
        )

    return " ".join(parts)


async def run_startup_greeting(rt: JetRuntime) -> None:
    """Greet once per Windows boot; never re-greet on server restart within same boot."""
    cfg = load_config()
    g_cfg = cfg.get("greeting", {})
    current_boot_ts = int(psutil.boot_time())

    last_boot_raw = rt.memory.get_state("last_greeted_boot_ts")
    if last_boot_raw is not None:
        try:
            if abs(current_boot_ts - float(last_boot_raw)) < 60:
                rt.greeting_status = {
                    "fired": False,
                    "reason": "already_greeted_this_boot",
                    "boot_ts": current_boot_ts,
                    "last_greeted_at": rt.memory.get_state("last_greeted_at"),
                }
                return
        except ValueError:
            pass

    if not g_cfg.get("enabled", True):
        rt.greeting_status = {
            "fired": False,
            "reason": "disabled_in_config",
            "boot_ts": current_boot_ts,
        }
        return

    now = datetime.now()
    if _is_in_quiet_hours(
        now,
        str(g_cfg.get("quiet_hours_start", "23:00")),
        str(g_cfg.get("quiet_hours_end", "07:00")),
    ):
        rt.greeting_status = {
            "fired": False,
            "reason": "quiet_hours",
            "boot_ts": current_boot_ts,
        }
        return

    audio_ready, net_ready = await _wait_for_audio_and_network(timeout_sec=8.0)
    is_muted, _ = await asyncio.to_thread(get_system_mute_and_volume)
    stats = await asyncio.to_thread(collect_system_stats)
    pending = rt.memory.get_pending_reminders()

    weather_summary = ""
    if g_cfg.get("briefing_enabled", True) and net_ready:
        try:
            w_res = await asyncio.to_thread(execute_tool, "get_weather", {}, rt.memory, "system")
            if w_res.get("ok"):
                w_data = w_res.get("data") or {}
                cur = w_data.get("current") or {}
                today = w_data.get("today") or {}
                weather_summary = (
                    f"Weather in {w_data.get('city', 'your area')}: {cur.get('temp_c')}°C and "
                    f"{str(cur.get('condition', '')).lower()}, with a high of {today.get('high_c')}°C and "
                    f"a low of {today.get('low_c')}°C."
                )
        except Exception:
            weather_summary = ""

    greeting_text = _build_greeting_text(cfg, stats, len(pending), weather_summary=weather_summary)

    # Persist boot ID immediately so restarts within this boot will never re-greet
    rt.memory.set_state("last_greeted_boot_ts", str(current_boot_ts))
    rt.memory.set_state("last_greeted_at", now.isoformat(timespec="seconds"))
    msg_row = rt.memory.add_message("assistant", greeting_text, source="greeting")
    rt.memory.log_action(
        "startup_greeting",
        {"boot_ts": current_boot_ts, "muted": is_muted, "audio_ready": audio_ready, "net_ready": net_ready},
        {"message": greeting_text},
        success=True,
        source="system",
    )

    rt.greeting_status = {
        "fired": True,
        "reason": "greeted",
        "boot_ts": current_boot_ts,
        "text": greeting_text,
        "muted": is_muted,
        "audio_ready": audio_ready,
        "net_ready": net_ready,
        "message_id": msg_row["id"],
    }

    await rt.broadcast({"type": "transcript", "message": msg_row})

    if is_muted or os.environ.get("JET_DISABLE_LOCAL_GREETING_AUDIO") == "1":
        return

    if rt.clients:
        await rt.stream_speech(greeting_text, asyncio.Event())
        await rt.broadcast({"type": "state", "state": "idle", "step": ""})
        return

    # Buffer briefly so a browser opened by run_jet.bat plays it in the UI; otherwise play locally
    async with rt._greeting_lock:
        rt._pending_greeting_payload = {"text": greeting_text, "muted": is_muted}

    await asyncio.sleep(5.0)
    async with rt._greeting_lock:
        still_pending = rt._pending_greeting_payload is not None
        if still_pending:
            rt._pending_greeting_payload = None

    if still_pending and net_ready:
        try:
            if rt.hands_free:
                rt.hands_free.notify_activity(tts_active=True)
            mp3_bytes = await synthesize_sentence_mp3(greeting_text)
            if mp3_bytes:
                await asyncio.to_thread(play_mp3_bytes_locally, mp3_bytes)
        except Exception:
            pass
        finally:
            if rt.hands_free:
                rt.hands_free.notify_activity(tts_active=False)


async def _reminder_loop(rt: JetRuntime) -> None:
    while True:
        try:
            due = rt.memory.get_due_reminders()
            for rem in due:
                if rt.memory.mark_reminder_triggered(rem["id"]):
                    alert_text = f"Reminder: {rem['text']}"
                    msg = rt.memory.add_message("assistant", alert_text, source="reminder")
                    await rt.broadcast({"type": "reminder_due", "reminder": rem})
                    await rt.broadcast({"type": "transcript", "message": msg})
                    if rt.clients:
                        await rt.stream_speech(alert_text, asyncio.Event())
                        await rt.broadcast({"type": "state", "state": "idle", "step": ""})
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        await asyncio.sleep(5.0)


async def _learning_loop(rt: JetRuntime) -> None:
    """Brick 5: nightly local consolidation check (no LLM, no network)."""
    from core.learning_engine import LearningEngine

    while True:
        try:
            engine = LearningEngine(rt.memory, load_config())
            summary = await asyncio.to_thread(engine.maybe_run_consolidation)
            if summary:
                await rt.broadcast({"type": "learning_consolidation",
                                    "patterns": summary.get("patterns", 0),
                                    "offers": len(summary.get("offers", []))})
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        await asyncio.sleep(900.0)  # check every 15 minutes; engine decides due-ness


async def _stats_loop(rt: JetRuntime) -> None:
    while True:
        try:
            if rt.clients:
                stats = await asyncio.to_thread(collect_system_stats)
                await rt.broadcast({"type": "stats", "stats": stats})
        except asyncio.CancelledError:
            break
        except Exception:
            pass
        await asyncio.sleep(3.0)


runtime = JetRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    runtime._loop = asyncio.get_running_loop()
    bind_diagnostics_provider(runtime._build_diagnostics_snapshot)
    await asyncio.gather(
        asyncio.to_thread(validate_groq_key_once, True),
        asyncio.to_thread(validate_openai_compat_provider_once, "gemini", True),
        asyncio.to_thread(validate_openai_compat_provider_once, "openrouter", True),
    )
    if os.environ.get("JET_DISABLE_HANDSFREE") != "1":
        runtime.hands_free = HandsFreeController(
            memory=runtime.memory,
            on_event=runtime._hf_on_event,
            on_command_audio=runtime._hf_on_command_wav,
            on_barge_in_stop=runtime._hf_on_barge_in_stop,
            on_barge_in_wake=runtime._hf_on_barge_in_wake,
            speaker_verifier=runtime.speaker,
        )
        await asyncio.to_thread(runtime.hands_free.start, True)
    runtime._bg_tasks = [
        asyncio.create_task(run_startup_greeting(runtime)),
        asyncio.create_task(_reminder_loop(runtime)),
        asyncio.create_task(_stats_loop(runtime)),
        asyncio.create_task(_learning_loop(runtime)),
    ]
    try:
        yield
    finally:
        for task in runtime._bg_tasks:
            task.cancel()
        for task in runtime._bg_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        if runtime.hands_free is not None:
            await asyncio.to_thread(runtime.hands_free.stop)
        bind_diagnostics_provider(None)
        runtime.memory.close()


app = FastAPI(title="JET Phase 1A", version="1.0.0", lifespan=lifespan)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="UI not found.")
    return FileResponse(str(index_path))


def _require_localhost(request: Request) -> None:
    """Setup writes API keys to .env: localhost callers only, always."""
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Setup is only available from this PC.")


@app.get("/setup")
async def setup_page() -> FileResponse:
    setup_path = STATIC_DIR / "setup.html"
    if not setup_path.exists():
        raise HTTPException(status_code=404, detail="Setup page not found.")
    return FileResponse(str(setup_path))


@app.get("/api/setup/status")
async def setup_status_api(request: Request) -> JSONResponse:
    _require_localhost(request)
    from core.setup import setup_status

    return JSONResponse(setup_status())


@app.post("/api/setup")
async def setup_apply_api(request: Request, payload: dict[str, Any]) -> JSONResponse:
    """First-run wizard save: keys -> local .env only, never echoed back."""
    _require_localhost(request)
    from core.setup import apply_setup

    try:
        res = await asyncio.to_thread(apply_setup, payload or {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Refresh provider validation so the wizard's Test buttons see new keys.
    await asyncio.gather(
        asyncio.to_thread(validate_groq_key_once, True),
        asyncio.to_thread(validate_openai_compat_provider_once, "gemini", True),
        asyncio.to_thread(validate_openai_compat_provider_once, "openrouter", True),
    )
    return JSONResponse(res)


@app.get("/health")
async def health() -> JSONResponse:
    cfg = load_config()
    providers = await check_providers_health()
    stats = await asyncio.to_thread(collect_system_stats)
    return JSONResponse(
        {
            "status": "ok",
            "bind": f"{cfg['server']['host']}:{cfg['server']['port']}",
            "providers": providers,
            "stt": {
                "mode": cfg["models"].get("stt_mode", "auto"),
                "primary": cfg["models"].get("groq_stt_model", "whisper-large-v3-turbo"),
                "fallback": cfg["models"].get("local_stt_model", "base"),
                "local_model_loaded": is_local_stt_loaded(),
            },
            "tts": {
                "engine": "edge-tts",
                "voice": cfg["voice"]["name"],
                "speed": cfg["voice"]["speed"],
                "pitch": cfg["voice"]["pitch"],
            },
            "cpu_threads_cap": cfg.get("cpu_threads", 4),
            "stats": stats,
            "usage": get_budget_snapshot(runtime.memory),
            "personality_settings": resolve_personality_settings(cfg),
            "fps": runtime.get_fps_info(),
            "hands_free": runtime.hands_free.get_status() if runtime.hands_free else {"enabled": False, "stream_open": False},
            "speaker": runtime.speaker.get_status(),
            "greeting": runtime.greeting_status,
        }
    )


@app.post("/api/telemetry")
async def client_telemetry_api(payload: dict[str, Any]) -> JSONResponse:
    if "fps" in payload and payload["fps"] is not None:
        try:
            runtime.client_fps = round(max(0.0, float(payload["fps"])), 1)
            runtime.last_fps_ts = datetime.now().timestamp()
        except (TypeError, ValueError):
            pass
    return JSONResponse({"ok": True, "fps": runtime.get_fps_info()})


@app.post("/api/providers/test")
async def test_provider_api(payload: dict[str, Any]) -> JSONResponse:
    provider = str((payload or {}).get("provider", "")).strip().lower()
    if provider not in ("groq", "gemini", "openrouter", "ollama"):
        raise HTTPException(status_code=400, detail="Unsupported provider")
    res = await test_provider_connection(provider, runtime.memory)
    await runtime.broadcast({"type": "usage_updated", "usage": get_budget_snapshot(runtime.memory)})
    return JSONResponse(res)


@app.get("/api/diagnostics")
async def diagnostics_api() -> JSONResponse:
    res = await asyncio.to_thread(execute_tool, "run_diagnostics", {}, runtime.memory, "api")
    return JSONResponse(res)


@app.get("/api/speaker/status")
async def speaker_status_api() -> JSONResponse:
    return JSONResponse(runtime.speaker.get_status())


@app.post("/api/speaker/config")
async def speaker_config_api(payload: dict[str, Any]) -> JSONResponse:
    sv_patch = {k: payload[k] for k in ("enabled", "mode", "threshold") if k in payload}
    updated = await asyncio.to_thread(update_config, {"speaker_verification": sv_patch})
    status = runtime.speaker.get_status()
    await runtime.broadcast({"type": "config_updated", "config": updated})
    await runtime.broadcast({"type": "speaker_updated", "speaker": status})
    return JSONResponse({"ok": True, "speaker": status, "config": updated})


@app.post("/api/speaker/enroll-phrase")
async def speaker_enroll_phrase_api(
    audio: UploadFile = File(...),
    phrase_index: int = Form(...),
    session_id: str = Form("default"),
) -> JSONResponse:
    raw_bytes = await audio.read()
    try:
        res = await asyncio.to_thread(
            runtime.speaker.enroll_session_add_phrase,
            session_id,
            phrase_index,
            raw_bytes,
            "auto",
        )
    finally:
        raw_bytes = b""
    if res.get("completed"):
        await runtime.broadcast({"type": "speaker_updated", "speaker": runtime.speaker.get_status()})
    status_code = 200 if res.get("ok") else 400
    return JSONResponse(res, status_code=status_code)


@app.post("/api/speaker/enroll-reset")
async def speaker_enroll_reset_api(payload: dict[str, Any] | None = None) -> JSONResponse:
    sid = str((payload or {}).get("session_id", "default"))
    runtime.speaker.clear_enrollment_session(sid)
    return JSONResponse({"ok": True})


@app.delete("/api/speaker")
async def speaker_delete_api() -> JSONResponse:
    res = await asyncio.to_thread(runtime.speaker.delete_voiceprint)
    await runtime.broadcast({"type": "speaker_updated", "speaker": res["status"]})
    return JSONResponse(res)


@app.get("/api/config")
async def get_config_api() -> JSONResponse:
    return JSONResponse(load_config())


@app.post("/api/config")
async def update_config_api(payload: dict[str, Any]) -> JSONResponse:
    updated = await asyncio.to_thread(update_config, payload)
    if runtime.hands_free:
        runtime.hands_free.refresh_config(open_stream=True)
    await runtime.broadcast({"type": "config_updated", "config": updated})
    return JSONResponse(updated)


@app.post("/api/handsfree/mute")
async def handsfree_mute_api(payload: dict[str, Any]) -> JSONResponse:
    muted = bool(payload.get("muted", True))
    if runtime.hands_free:
        status = runtime.hands_free.set_muted(muted)
    else:
        update_config({"hands_free": {"muted": muted}})
        status = {"enabled": False, "muted": muted, "stream_open": False, "mode": "muted" if muted else "disabled"}
    await runtime.broadcast({"type": "config_updated", "config": load_config()})
    return JSONResponse(status)


@app.get("/api/history")
async def get_history_api() -> JSONResponse:
    return JSONResponse(
        {
            "messages": runtime.memory.get_recent_messages(limit=80),
            "action_log": runtime.memory.get_action_log(limit=40),
            "reminders": runtime.memory.get_pending_reminders(),
            "facts": runtime.memory.list_facts(limit=30),
        }
    )


@app.get("/api/greeting")
async def get_greeting_api() -> JSONResponse:
    return JSONResponse(runtime.greeting_status)


@app.get("/api/usage")
async def get_usage_api() -> JSONResponse:
    return JSONResponse(get_budget_snapshot(runtime.memory))


@app.post("/api/tts/preview")
async def tts_preview_api(payload: dict[str, Any]) -> Response:
    cfg = load_config()
    voice = str(payload.get("voice") or cfg["voice"]["name"])
    speed = payload.get("speed", cfg["voice"]["speed"])
    pitch = payload.get("pitch", cfg["voice"]["pitch"])
    text = str(payload.get("text") or "All systems online. Ready when you are.").strip()
    mp3_bytes = await synthesize_sentence_mp3(text, voice=voice, speed=speed, pitch=pitch)
    if not mp3_bytes:
        raise HTTPException(status_code=502, detail="TTS synthesis produced empty audio.")
    return Response(content=mp3_bytes, media_type="audio/mpeg")


@app.post("/api/chat")
async def chat_api(payload: dict[str, Any]) -> JSONResponse:
    text = str(payload.get("text", "")).strip()
    speak = bool(payload.get("speak", True))
    if not text:
        raise HTTPException(status_code=400, detail="Field 'text' is required.")
    res = await runtime.process_user_text(text, speak=speak)
    return JSONResponse(res)


@app.post("/api/voice")
async def voice_upload_api(
    audio: UploadFile = File(...),
    duration_sec: float | None = Form(None),
) -> JSONResponse:
    raw_bytes = await audio.read()
    filename = audio.filename or "recording.webm"
    await runtime.broadcast({"type": "state", "state": "thinking", "step": "Transcribing audio..."})
    stt = await asyncio.to_thread(transcribe_audio, raw_bytes, filename, runtime.memory, duration_sec)
    await runtime.broadcast({"type": "usage_updated", "usage": get_budget_snapshot(runtime.memory)})
    for warn_text in check_budget_warnings(runtime.memory):
        warn_msg = runtime.memory.add_message("assistant", warn_text, source="budget")
        await runtime.broadcast({"type": "transcript", "message": warn_msg})

    if not stt.get("ok") or not stt.get("text"):
        err = stt.get("error") or "No speech detected."
        err_msg = runtime.memory.add_message("assistant", err, source="stt")
        await runtime.broadcast({"type": "transcript", "message": err_msg})
        await runtime.broadcast({"type": "state", "state": "error", "step": err[:80]})
        await asyncio.sleep(1.0)
        await runtime.broadcast({"type": "state", "state": "idle", "step": ""})
        return JSONResponse({"ok": False, "stt": stt}, status_code=400 if not stt.get("ok") else 200)

    transcript_text = stt["text"]
    chat_res = await runtime.process_user_text(transcript_text, speak=True)
    return JSONResponse({"ok": True, "stt": stt, "response": chat_res})


@app.post("/api/stop")
async def stop_api() -> JSONResponse:
    await runtime.stop_current_task()
    return JSONResponse({"ok": True, "state": "idle"})


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    runtime.clients.add(ws)
    try:
        stats = await asyncio.to_thread(collect_system_stats)
        await ws.send_json(
            {
                "type": "init",
                "state": runtime.current_state,
                "step": runtime.current_step,
                "history": runtime.memory.get_recent_messages(limit=80),
                "action_log": runtime.memory.get_action_log(limit=30),
                "reminders": runtime.memory.get_pending_reminders(),
                "config": load_config(),
                "stats": stats,
                "usage": get_budget_snapshot(runtime.memory),
                "hands_free": runtime.hands_free.get_status() if runtime.hands_free else {"enabled": False, "stream_open": False},
                "speaker": runtime.speaker.get_status(),
                "greeting": runtime.greeting_status,
            }
        )
        # Deliver startup greeting audio if waiting for browser UI
        asyncio.create_task(runtime.deliver_pending_greeting_to_ws(ws))

        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            if mtype == "text_input":
                text = str(msg.get("text", "")).strip()
                if text:
                    asyncio.create_task(runtime.process_user_text(text, speak=True))
            elif mtype == "client_state":
                st = str(msg.get("state", "idle"))
                if st in ("idle", "listening"):
                    await runtime.broadcast({"type": "state", "state": st, "step": "Listening..." if st == "listening" else ""})
            elif mtype == "confirm_response":
                cid = str(msg.get("confirm_id", ""))
                approved = bool(msg.get("approved", False))
                runtime.resolve_confirmation(cid, approved)
            elif mtype == "tts_playback":
                active = bool(msg.get("active", False))
                if runtime.hands_free:
                    runtime.hands_free.notify_activity(tts_active=active)
                if not active:
                    runtime._tts_playback_event.set()
            elif mtype == "set_mute":
                muted = bool(msg.get("muted", False))
                if runtime.hands_free:
                    runtime.hands_free.set_muted(muted)
                    await runtime.broadcast({"type": "config_updated", "config": load_config()})
            elif mtype == "stop":
                await runtime.stop_current_task()
    except WebSocketDisconnect:
        pass
    finally:
        runtime.clients.discard(ws)


if __name__ == "__main__":
    cfg = load_config()
    uvicorn.run(
        "server:app",
        host="127.0.0.1",
        port=int(cfg.get("server", {}).get("port", 8765)),
        reload=False,
        log_level="info",
    )
