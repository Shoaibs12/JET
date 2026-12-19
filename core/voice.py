"""Speech-to-text (STT Auto/Cloud/Local with Whisper budget & clip preservation) and sentence-streamed edge-tts."""

from __future__ import annotations

import asyncio
import ctypes
from datetime import datetime
import importlib.util
import io
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any, AsyncIterator

import edge_tts
from groq import AuthenticationError, Groq

from core.brain import _is_rate_limit_exception, mark_groq_auth_invalid, rate_limits
from core.config import (
    apply_thread_limits,
    get_groq_api_key,
    get_named_folders,
    load_config,
    normalize_pitch,
    normalize_rate,
)
from core.memory import MemoryStore

_LOCAL_STT_LOCK = threading.Lock()
_LOCAL_STT_MODEL: Any = None
SHORT_CLIP_MAX_SEC = 3.5


def is_local_stt_loaded() -> bool:
    """Return True if the faster-whisper fallback model is currently loaded in RAM."""
    return _LOCAL_STT_MODEL is not None


def unload_local_stt_model() -> bool:
    """Brick 7 perf hook: drop the lazy faster-whisper model to free RAM."""
    global _LOCAL_STT_MODEL
    with _LOCAL_STT_LOCK:
        was_loaded = _LOCAL_STT_MODEL is not None
        _LOCAL_STT_MODEL = None
    return was_loaded


def is_local_stt_installed() -> bool:
    """Return True if faster-whisper package is available in the environment."""
    return importlib.util.find_spec("faster_whisper") is not None


def _clean_text_for_speech(text: str) -> str:
    """Strip markdown symbols so TTS reads responses naturally."""
    cleaned = re.sub(r"```[\s\S]*?```", " code snippet omitted. ", text)
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"[`*_~#>]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def split_sentences(text: str) -> list[str]:
    """Split response text into concise speakable sentences."""
    cleaned = _clean_text_for_speech(text)
    if not cleaned:
        return []

    raw_parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])", cleaned)
    sentences: list[str] = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= 240:
            sentences.append(part)
        else:
            subparts = re.split(r"(?<=[,;:])\s+", part)
            buf = ""
            for sub in subparts:
                if len(buf) + len(sub) + 1 <= 240:
                    buf = f"{buf} {sub}".strip()
                else:
                    if buf:
                        sentences.append(buf)
                    buf = sub
            if buf:
                sentences.append(buf)
    return sentences


async def synthesize_sentence_mp3(
    text: str,
    voice: str | None = None,
    speed: str | int | None = None,
    pitch: str | int | None = None,
) -> bytes:
    """Synthesize a single sentence to MP3 bytes via edge-tts."""
    cfg = load_config()
    v_cfg = cfg.get("voice", {})
    chosen_voice = voice or v_cfg.get("name", "en-GB-RyanNeural")
    chosen_rate = normalize_rate(speed if speed is not None else v_cfg.get("speed", "+0%"))
    chosen_pitch = normalize_pitch(pitch if pitch is not None else v_cfg.get("pitch", "+0Hz"))

    cleaned = _clean_text_for_speech(text)
    if not cleaned:
        return b""

    communicate = edge_tts.Communicate(
        text=cleaned,
        voice=chosen_voice,
        rate=chosen_rate,
        pitch=chosen_pitch,
    )
    chunks: list[bytes] = []
    async for chunk in communicate.stream():
        if chunk.get("type") == "audio" and chunk.get("data"):
            chunks.append(chunk["data"])
    return b"".join(chunks)


async def stream_tts_sentences(
    text: str,
    cancel_event: asyncio.Event | None = None,
    voice: str | None = None,
    speed: str | int | None = None,
    pitch: str | int | None = None,
) -> AsyncIterator[tuple[int, str, bytes]]:
    """Yield (sentence_index, sentence_text, mp3_bytes) one sentence at a time."""
    sentences = split_sentences(text)
    for idx, sentence in enumerate(sentences):
        if cancel_event and cancel_event.is_set():
            break
        mp3_bytes = await synthesize_sentence_mp3(
            sentence,
            voice=voice,
            speed=speed,
            pitch=pitch,
        )
        if cancel_event and cancel_event.is_set():
            break
        if mp3_bytes:
            yield idx, sentence, mp3_bytes


def play_mp3_bytes_locally(mp3_bytes: bytes) -> bool:
    """Play MP3 audio locally via Windows winmm MCI (used only for headless startup greeting)."""
    if not mp3_bytes or os.name != "nt":
        return False

    tmp_path: Path | None = None
    alias = f"jet_audio_{int(time.time() * 1000)}"
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".mp3") as tmp:
            tmp.write(mp3_bytes)
            tmp_path = Path(tmp.name)

        winmm = ctypes.windll.winmm
        err_open = winmm.mciSendStringW(f'open "{tmp_path}" type mpegvideo alias {alias}', None, 0, None)
        if err_open != 0:
            return False
        err_play = winmm.mciSendStringW(f"play {alias} wait", None, 0, None)
        winmm.mciSendStringW(f"close {alias}", None, 0, None)
        return err_play == 0
    except Exception:
        return False
    finally:
        if tmp_path and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _get_local_stt_model() -> Any:
    """Lazy-load faster-whisper 'base' int8 CPU model with <=4 threads."""
    global _LOCAL_STT_MODEL
    with _LOCAL_STT_LOCK:
        if _LOCAL_STT_MODEL is None:
            cfg = load_config()
            threads = min(4, int(cfg.get("cpu_threads", 4)))
            apply_thread_limits(threads)
            from faster_whisper import WhisperModel

            models_cfg = cfg.get("models", {})
            model_name = models_cfg.get("local_stt_model", "base")
            compute_type = models_cfg.get("local_stt_compute_type", "int8")
            _LOCAL_STT_MODEL = WhisperModel(
                model_name,
                device="cpu",
                compute_type=compute_type,
                cpu_threads=threads,
                num_workers=1,
            )
        return _LOCAL_STT_MODEL


def _estimate_duration_sec(audio_bytes: bytes, duration_hint: float | None = None) -> float:
    if duration_hint is not None and duration_hint > 0:
        return float(duration_hint)
    try:
        import av

        with av.open(io.BytesIO(audio_bytes)) as container:
            if container.duration:
                return float(container.duration) / 1_000_000.0
    except Exception:
        pass
    # Conservative fallback for webm/opus (~12 KB/s)
    return len(audio_bytes) / 12000.0


def _preserve_failed_clip(audio_bytes: bytes, filename: str) -> Path | None:
    """Save failed STT audio clip under Documents/JET/FailedClips so nothing is lost."""
    try:
        clips_dir = get_named_folders()["documents"] / "JET" / "FailedClips"
        clips_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(filename).suffix or ".webm"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        target = clips_dir / f"clip_{ts}{ext}"
        target.write_bytes(audio_bytes)
        return target
    except Exception:
        return None


def _decode_audio_16k_mono(audio_bytes: bytes) -> Any:
    """Decode audio bytes in-memory to 16kHz mono float32 numpy array (avoids av>=19 metadata_errors bug)."""
    import av
    import numpy as np

    chunks = []
    with av.open(io.BytesIO(audio_bytes)) as container:
        resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
        for frame in container.decode(audio=0):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        for rf in resampler.resample(None):
            chunks.append(rf.to_ndarray().reshape(-1))

    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32)


def _run_local_stt(audio_bytes: bytes, _filename: str = "recording.webm") -> str:
    audio_array = _decode_audio_16k_mono(audio_bytes)
    if len(audio_array) == 0:
        return ""
    model = _get_local_stt_model()
    segments, _info = model.transcribe(audio_array, beam_size=1, vad_filter=True)
    return " ".join(seg.text.strip() for seg in segments if seg.text).strip()


def _run_groq_whisper(
    audio_bytes: bytes,
    filename: str,
    whisper_model: str,
    api_key: str,
    memory: MemoryStore | None,
) -> str:
    if memory is not None:
        memory.increment_api_usage(whisper_model, requests=1, tokens=0)
    client = Groq(api_key=api_key, timeout=20.0, max_retries=0)
    raw_resp = client.audio.transcriptions.with_raw_response.create(
        file=(filename, audio_bytes),
        model=whisper_model,
        response_format="text",
    )
    headers = getattr(raw_resp, "headers", None)
    rate_limits.record_headers(whisper_model, headers)
    transcript = raw_resp.parse()
    return str(transcript).strip()


def transcribe_audio(
    audio_bytes: bytes,
    filename: str = "recording.webm",
    memory: MemoryStore | None = None,
    duration_sec: float | None = None,
) -> dict[str, Any]:
    """
    Transcribe audio bytes respecting STT mode ('auto', 'cloud', 'local'),
    Groq Whisper 100/day budget, 429 cooldown fallback, and clip preservation.
    """
    if not audio_bytes:
        return {"ok": False, "text": "", "engine": "none", "error": "Empty audio payload."}

    cfg = load_config()
    models_cfg = cfg.get("models", {})
    stt_mode = str(models_cfg.get("stt_mode", "auto")).lower()
    if stt_mode not in ("auto", "cloud", "local"):
        stt_mode = "auto"

    whisper_model = str(models_cfg.get("groq_stt_model", "whisper-large-v3-turbo"))
    groq_key = get_groq_api_key()
    local_available = is_local_stt_installed()
    clip_sec = _estimate_duration_sec(audio_bytes, duration_sec)

    # Decide preferred order
    prefer_local = False
    if stt_mode == "local":
        prefer_local = True
    elif stt_mode == "auto" and local_available and clip_sec <= SHORT_CLIP_MAX_SEC:
        prefer_local = True

    local_error: str | None = None
    groq_error: str | None = None

    if prefer_local:
        try:
            text = _run_local_stt(audio_bytes, filename)
            return {
                "ok": True,
                "text": text,
                "engine": "faster-whisper",
                "duration_sec": round(clip_sec, 2),
                "error": None,
            }
        except Exception as exc:
            local_error = str(exc)
            if stt_mode == "local":
                saved = _preserve_failed_clip(audio_bytes, filename)
                msg = f"Local STT failed ({local_error}). Please type your command."
                if saved:
                    msg += f" Clip saved to {saved}."
                return {"ok": False, "text": "", "engine": "none", "error": msg, "saved_clip": str(saved) if saved else None}

    # Try Groq Whisper unless cooling down or missing key
    if groq_key and not rate_limits.is_cooling_down(whisper_model):
        try:
            text = _run_groq_whisper(audio_bytes, filename, whisper_model, groq_key, memory)
            return {
                "ok": True,
                "text": text,
                "engine": "groq-whisper",
                "duration_sec": round(clip_sec, 2),
                "error": None,
            }
        except Exception as exc:
            if isinstance(exc, AuthenticationError) or getattr(exc, "status_code", None) == 401:
                mark_groq_auth_invalid(str(exc))
            is_429, err_headers = _is_rate_limit_exception(exc)
            groq_error = str(exc)
            if is_429:
                retry_after = rate_limits.parse_retry_after(err_headers, default_sec=60.0)
                until = rate_limits.mark_cooldown(whisper_model, retry_after, err_headers)
                if memory is not None:
                    memory.log_action(
                        "whisper_rate_limit",
                        {"model": whisper_model, "retry_after_sec": retry_after},
                        {"status": 429, "cooldown_until": until},
                        success=False,
                        source="stt",
                    )

    # Fallback to local faster-whisper if not already tried
    if not prefer_local and local_available:
        try:
            text = _run_local_stt(audio_bytes, filename)
            return {
                "ok": True,
                "text": text,
                "engine": "faster-whisper",
                "duration_sec": round(clip_sec, 2),
                "error": groq_error,
            }
        except Exception as exc:
            local_error = str(exc)

    # Preserve audio clip so user never loses recording
    saved = _preserve_failed_clip(audio_bytes, filename)
    detail = (
        f"Voice transcription unavailable (Groq: {groq_error or 'cooling down/unconfigured'}; "
        f"Local: {local_error or 'unavailable'}). Please type your request."
    )
    if saved:
        detail += f" Audio clip preserved at {saved}."
    return {
        "ok": False,
        "text": "",
        "engine": "none",
        "error": detail,
        "saved_clip": str(saved) if saved else None,
    }
