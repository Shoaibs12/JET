"""Always-on local wake-word detection (pluggable WakeEngine + Vosk), VAD, conversation mode, and barge-in."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from datetime import datetime
import io
import json
import os
from pathlib import Path
import queue
import shutil
import threading
import time
from typing import Any, Callable
import urllib.request
import wave
import zipfile

try:
    import numpy as np
except ImportError:  # Linux test environment
    np = None  # type: ignore

from core.config import BASE_DIR, load_config
from core.memory import MemoryStore

SAMPLE_RATE = 16000
CHANNELS = 1
FRAME_SAMPLES = 1600  # 100 ms per frame at 16 kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # int16
FRAME_SEC = FRAME_SAMPLES / SAMPLE_RATE

VOSK_MODEL_NAME = "vosk-model-small-en-us-0.15"
VOSK_MODEL_URL = f"https://alphacephei.com/vosk/models/{VOSK_MODEL_NAME}.zip"
MODELS_DIR = BASE_DIR / "models"
VOSK_MODEL_DIR = MODELS_DIR / VOSK_MODEL_NAME

# Phonetic aliases for phrases whose exact token may be absent from small English lexicon
PHRASE_VARIANTS: dict[str, tuple[str, ...]] = {
    "hey jet": ("hey jet",),
    "yo jet": ("yo jet",),
    "hi jet": ("hi jet",),
    "hello jet": ("hello jet",),
    "oho jet": ("oho jet", "oh ho jet", "oh oh jet"),
    "okay jet": ("okay jet", "ok jet"),
    "jet wake up": ("jet wake up",),
    "jet": ("jet",),
}

CONVERSATION_EXIT_PHRASES = {
    "that's all",
    "thats all",
    "that is all",
    "nothing else",
    "no thanks",
    "thank you that's all",
    "thanks that's all",
    "never mind",
    "goodbye",
    "bye",
}


@dataclass(frozen=True)
class WakeDetection:
    phrase: str
    confidence: float
    engine: str
    is_barge_in: bool = False
    raw_text: str = ""


class WakeEngine(ABC):
    """Pluggable local wake-word detection interface (Vosk in 1A; openWakeWord/Porcupine in 1B+)."""

    name: str = "abstract"

    @abstractmethod
    def load(self) -> None:
        """Load local offline wake model into memory."""

    @abstractmethod
    def update_phrases(self, phrases: list[dict[str, Any]], barge_in_only: bool = False) -> None:
        """Configure active wake phrases and sensitivities."""

    @abstractmethod
    def process_frame(
        self, pcm16_bytes: bytes, rms: float = 0.0, timestamp: float | None = None
    ) -> WakeDetection | None:
        """Process one 16 kHz mono int16 PCM audio frame and return WakeDetection if matched."""

    @abstractmethod
    def reset(self) -> None:
        """Reset decoder state after an utterance or transition."""

    @abstractmethod
    def close(self) -> None:
        """Release underlying recognizer/model resources."""


def ensure_vosk_model(model_dir: Path | None = None) -> Path:
    """Download and extract vosk-model-small-en-us-0.15 locally if not already present."""
    target = model_dir or VOSK_MODEL_DIR
    if target.exists() and (target / "conf").exists():
        return target

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    zip_path = MODELS_DIR / f"{VOSK_MODEL_NAME}.zip"
    tmp_extract = MODELS_DIR / f".tmp_{VOSK_MODEL_NAME}"
    if tmp_extract.exists():
        shutil.rmtree(tmp_extract, ignore_errors=True)

    urllib.request.urlretrieve(VOSK_MODEL_URL, zip_path)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp_extract)
        extracted = tmp_extract / VOSK_MODEL_NAME
        if not extracted.exists():
            # Fallback if archive root contains files directly
            extracted = tmp_extract
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        shutil.move(str(extracted), str(target))
    finally:
        shutil.rmtree(tmp_extract, ignore_errors=True)
        if zip_path.exists():
            try:
                zip_path.unlink()
            except OSError:
                pass
    return target


class VoskWakeEngine(WakeEngine):
    """Grammar-constrained offline keyword spotter using Vosk small English."""

    name = "vosk-small-en"

    def __init__(self, model_dir: Path | None = None) -> None:
        self.model_dir = model_dir or VOSK_MODEL_DIR
        self._lock = threading.RLock()
        self._model: Any = None
        self._recognizer: Any = None
        self._vocab: set[str] | None = None
        self._phrases_cfg: list[dict[str, Any]] = []
        self._barge_in_only: bool = False
        self._variant_map: dict[str, tuple[str, float, bool]] = {}
        self._last_partial: str = ""
        self._last_partial_ts: float = 0.0

    def load(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            import vosk

            vosk.SetLogLevel(-1)
            resolved = ensure_vosk_model(self.model_dir)
            self._model = vosk.Model(str(resolved))
            self._vocab = self._load_vocab(resolved)
            self._rebuild_recognizer()

    @staticmethod
    def _load_vocab(model_dir: Path) -> set[str] | None:
        for rel in ("graph/words.txt", "words.txt"):
            p = model_dir / rel
            if p.exists():
                words: set[str] = set()
                with p.open("r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        parts = line.strip().split()
                        if parts:
                            words.add(parts[0].lower())
                return words
        return None

    def _in_vocab(self, phrase_text: str) -> bool:
        tokens = phrase_text.split()
        if not tokens:
            return False
        if self._vocab is not None:
            return all(tok in self._vocab for tok in tokens)
        if self._model is not None and hasattr(self._model, "vosk_model_find_word"):
            return all(int(self._model.vosk_model_find_word(tok)) >= 0 for tok in tokens)
        return True

    def _sensitivity_to_min_conf(self, sensitivity: float, is_barge_in: bool = False) -> float:
        base = max(0.32, min(0.92, 1.05 - float(sensitivity) * 0.65))
        if is_barge_in:
            return min(0.92, base + 0.06)
        return base

    def _rebuild_recognizer(self) -> None:
        if self._model is None:
            return
        import vosk

        grammar_terms: list[str] = []
        variant_map: dict[str, tuple[str, float, bool]] = {}

        if self._barge_in_only:
            # During TTS/execution: listen for "stop", "jet stop", and enabled wake phrases (bare unrelated speech stays [unk])
            for variant, canonical, sens in (("jet stop", "Jet stop", 0.60), ("stop", "Stop", 0.56)):
                if self._in_vocab(variant) and variant not in variant_map:
                    grammar_terms.append(variant)
                    variant_map[variant] = (canonical, sens, True)
            for item in self._phrases_cfg:
                if not item.get("enabled", False):
                    continue
                canonical = str(item.get("phrase", "")).strip()
                if not canonical:
                    continue
                sens = min(0.50, float(item.get("sensitivity", 0.55)))
                low = canonical.lower()
                for v in PHRASE_VARIANTS.get(low, (low,)):
                    if self._in_vocab(v) and v not in variant_map:
                        grammar_terms.append(v)
                        variant_map[v] = (canonical, sens, True)
        else:
            for item in self._phrases_cfg:
                if not item.get("enabled", False):
                    continue
                canonical = str(item.get("phrase", "")).strip()
                if not canonical:
                    continue
                sens = float(item.get("sensitivity", 0.55))
                low = canonical.lower()
                variants = PHRASE_VARIANTS.get(low, (low,))
                for v in variants:
                    if self._in_vocab(v) and v not in variant_map:
                        grammar_terms.append(v)
                        variant_map[v] = (canonical, sens, False)

        grammar_terms.append("[unk]")
        rec = vosk.KaldiRecognizer(self._model, SAMPLE_RATE, json.dumps(grammar_terms))
        rec.SetWords(True)
        self._recognizer = rec
        self._variant_map = variant_map
        self._last_partial = ""
        self._last_partial_ts = 0.0

    def update_phrases(self, phrases: list[dict[str, Any]], barge_in_only: bool = False) -> None:
        with self._lock:
            self._phrases_cfg = [dict(p) for p in phrases]
            self._barge_in_only = bool(barge_in_only)
            if self._model is not None:
                self._rebuild_recognizer()

    def reset(self) -> None:
        with self._lock:
            if self._recognizer is not None:
                self._recognizer.Reset()
            self._last_partial = ""
            self._last_partial_ts = 0.0

    def close(self) -> None:
        with self._lock:
            self._recognizer = None
            self._model = None

    def _match_result_dict(self, data: dict[str, Any], rms: float) -> WakeDetection | None:
        text = str(data.get("text", "")).strip().lower()
        if not text:
            return None
        words_raw = data.get("result") or []
        tokens = [w for w in words_raw if str(w.get("word", "")).lower() != "[unk]"]
        if not tokens:
            return None

        clean_text = " ".join(str(w.get("word", "")).lower() for w in tokens)
        matched_entry: tuple[str, str, float, bool] | None = None

        # Exact or trailing/leading phrase match among active variants
        for variant, (canonical, sens, is_barge) in self._variant_map.items():
            if clean_text == variant or clean_text.endswith(f" {variant}") or clean_text.startswith(f"{variant} "):
                matched_entry = (variant, canonical, sens, is_barge)
                break

        if matched_entry is None:
            return None

        variant, canonical, sens, is_barge = matched_entry
        var_words = variant.split()
        # Extract confidences for the matched slice
        confs = [float(w.get("conf", 0.0)) for w in tokens]
        if len(confs) >= len(var_words):
            # Best contiguous window match
            best_avg = 0.0
            best_min = 0.0
            for i in range(len(tokens) - len(var_words) + 1):
                if [str(t.get("word", "")).lower() for t in tokens[i : i + len(var_words)]] == var_words:
                    win = [float(t.get("conf", 0.0)) for t in tokens[i : i + len(var_words)]]
                    best_avg = sum(win) / len(win)
                    best_min = min(win)
                    break
            avg_conf = best_avg
            min_conf = best_min
        else:
            avg_conf = sum(confs) / len(confs)
            min_conf = min(confs)

        threshold = self._sensitivity_to_min_conf(sens, is_barge_in=is_barge)
        if avg_conf < threshold or min_conf < max(0.30, threshold - 0.22):
            return None
        if rms > 0 and rms < 180.0:
            return None

        return WakeDetection(
            phrase=canonical,
            confidence=round(avg_conf, 3),
            engine=self.name,
            is_barge_in=is_barge,
            raw_text=text,
        )

    def _find_partial_variant(self, partial: str) -> str | None:
        if not partial:
            return None
        cleaned = partial.replace("[unk]", "").strip()
        for variant in self._variant_map:
            if cleaned == variant or cleaned.endswith(f" {variant}") or cleaned.startswith(f"{variant} "):
                return variant
        return None

    def process_frame(
        self, pcm16_bytes: bytes, rms: float = 0.0, timestamp: float | None = None
    ) -> WakeDetection | None:
        with self._lock:
            if self._recognizer is None:
                return None

            accepted = self._recognizer.AcceptWaveform(pcm16_bytes)
            if accepted:
                data = json.loads(self._recognizer.Result())
                self._last_partial = ""
                self._last_partial_ts = 0.0
                return self._match_result_dict(data, rms=rms)

            partial_data = json.loads(self._recognizer.PartialResult())
            partial = str(partial_data.get("partial", "")).strip().lower()
            matched_var = self._find_partial_variant(partial)
            if matched_var:
                now = timestamp if timestamp is not None else time.monotonic()
                has_trailing_unk = "[unk]" in partial[partial.find(matched_var) + len(matched_var) :]
                if matched_var != self._last_partial:
                    self._last_partial = matched_var
                    self._last_partial_ts = now
                delay = 0.06 if self._barge_in_only else 0.25
                if has_trailing_unk or (now - self._last_partial_ts) >= delay or (self._barge_in_only and matched_var in ("stop", "jet stop")):
                    final_data = json.loads(self._recognizer.FinalResult())
                    self._last_partial = ""
                    self._last_partial_ts = 0.0
                    det = self._match_result_dict(final_data, rms=rms)
                    if det is not None:
                        return det
            else:
                self._last_partial = ""
                self._last_partial_ts = 0.0
            return None


def pcm16_rms(pcm16_bytes: bytes) -> float:
    """Compute RMS amplitude on 16-bit signed PCM frames."""
    if not pcm16_bytes:
        return 0.0
    if np is not None:
        arr = np.frombuffer(pcm16_bytes, dtype=np.int16).astype(np.float32)
        if arr.size == 0:
            return 0.0
        return float(np.sqrt(np.mean(arr * arr)))
    import array as _array
    import math as _math
    samples = _array.array("h")
    samples.frombytes(pcm16_bytes[: len(pcm16_bytes) // 2 * 2])
    if not samples:
        return 0.0
    return float(_math.sqrt(sum(int(s) * int(s) for s in samples) / len(samples)))


class NaturalBargeInDetector:
    """V3.1: sustained owner speech over TTS interrupts without 'Jet stop'.

    Pure decision logic over 100ms frame RMS values so it is testable with
    synthetic frames. Echo guard: speech must clear the TTS echo baseline by a
    sensitivity-scaled margin for ~300ms (3 frames); coughs/clicks (1 frame)
    and TTS echo at baseline level never trigger.
    """

    def __init__(self, sensitivity: float = 0.55, required_frames: int = 3) -> None:
        self.sensitivity = max(0.0, min(1.0, float(sensitivity)))
        self.required_frames = max(2, int(required_frames))
        self._streak = 0
        self._streak_peak = 0.0
        self.last_decision: dict[str, Any] = {}

    def threshold(self, echo_rms: float) -> float:
        # Higher sensitivity -> lower margin over echo. Floor keeps quiet
        # rooms/echo tails from self-interrupting.
        margin = 1.9 - 0.8 * self.sensitivity  # 1.9x .. 1.1x
        floor = 900.0 - 450.0 * self.sensitivity  # 900 .. 450
        return max(floor, float(echo_rms) * margin)

    def reset(self) -> None:
        self._streak = 0
        self._streak_peak = 0.0

    def feed(self, rms: float, echo_rms: float) -> dict[str, Any] | None:
        """Return a decision dict when sustained speech onset is confirmed."""
        thresh = self.threshold(echo_rms)
        if rms >= thresh:
            self._streak += 1
            self._streak_peak = max(self._streak_peak, rms)
        else:
            if self._streak:
                self.last_decision = {"event": "natural_barge_rejected", "reason": "too_short",
                                      "frames": self._streak, "peak_rms": round(self._streak_peak, 1),
                                      "threshold": round(thresh, 1), "echo_rms": round(float(echo_rms), 1)}
            self.reset()
            return None
        if self._streak >= self.required_frames:
            decision = {"event": "natural_barge_in", "frames": self._streak,
                        "peak_rms": round(self._streak_peak, 1), "rms": round(float(rms), 1),
                        "threshold": round(thresh, 1), "echo_rms": round(float(echo_rms), 1),
                        "sensitivity": self.sensitivity,
                        "onset_ms": self._streak * int(FRAME_SEC * 1000)}
            self.last_decision = decision
            self.reset()
            return decision
        return None


def pcm16_to_wav_bytes(frames: list[bytes], sample_rate: int = SAMPLE_RATE) -> bytes:
    """Encode raw 16 kHz mono int16 PCM frames into WAV bytes in memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(frames))
    return buf.getvalue()


def _is_quiet_hours_now(cfg: dict[str, Any]) -> bool:
    g = cfg.get("greeting", {})
    start_str = str(g.get("quiet_hours_start", "23:00"))
    end_str = str(g.get("quiet_hours_end", "07:00"))
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
    except Exception:
        return False
    now = datetime.now()
    now_m = now.hour * 60 + now.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m == end_m:
        return False
    if start_m < end_m:
        return start_m <= now_m < end_m
    return now_m >= start_m or now_m < end_m


class HandsFreeController:
    """
    Coordinates always-on 16 kHz local microphone streaming, wake detection,
    adaptive VAD command capture, 20s conversation mode, and barge-in cancellation.
    """

    def __init__(
        self,
        memory: MemoryStore,
        on_event: Callable[[dict[str, Any]], None],
        on_command_audio: Callable[[bytes, float, bool], None],
        on_barge_in_stop: Callable[[], None],
        wake_engine: WakeEngine | None = None,
        on_barge_in_wake: Callable[[str], None] | None = None,
        speaker_verifier: Any | None = None,
    ) -> None:
        self.memory = memory
        self.on_event = on_event
        self.on_command_audio = on_command_audio
        self.on_barge_in_stop = on_barge_in_stop
        self.on_barge_in_wake = on_barge_in_wake
        self.wake_engine: WakeEngine = wake_engine or VoskWakeEngine()
        self.speaker_verifier = speaker_verifier

        self._lock = threading.RLock()
        self._frame_queue: queue.Queue[bytes] = queue.Queue(maxsize=80)
        self._running = False
        self._worker_thread: threading.Thread | None = None
        self._stream: Any = None

        # Runtime state
        self.mode: str = "wake"  # wake | wait_command | recording | barge_in | muted | quiet_hours | processing
        self.conversation_active: bool = False
        self._wait_started_ts: float = 0.0
        self._wait_timeout_sec: float = 5.0
        self._tts_active: bool = False
        self._executing_active: bool = False
        self._tts_cooldown_until: float = 0.0
        self._tts_echo_rms: float = 180.0
        self._tts_spoken_has_stop: bool = False

        # VAD buffers
        self._noise_rms: float = 160.0
        self._pre_roll: deque[bytes] = deque(maxlen=8)  # 800ms pre-roll: first words kept
        self._natural_detector = NaturalBargeInDetector()
        self._natural_cooldown_until: float = 0.0
        self.last_natural_decision: dict[str, Any] | None = None
        self._recent_rms: deque[float] = deque(maxlen=18)
        self._cmd_frames: list[bytes] = []
        self._speech_frames: int = 0
        self._silence_frames: int = 0

        # Metrics
        self.wake_count: int = 0
        self.false_trigger_count: int = 0
        self.last_wake: dict[str, Any] | None = None
        self.last_speaker_check: dict[str, Any] | None = None
        self.last_error: str | None = None

    def set_speaker_verifier(self, verifier: Any) -> None:
        with self._lock:
            self.speaker_verifier = verifier

    @property
    def stream_open(self) -> bool:
        return self._stream is not None

    def _emit_status(self) -> None:
        cfg = load_config()
        hf = cfg.get("hands_free", {})
        muted = bool(hf.get("muted", False))
        quiet_paused = bool(hf.get("pause_in_quiet_hours", True)) and _is_quiet_hours_now(cfg)
        self.on_event(
            {
                "type": "handsfree_status",
                "enabled": bool(hf.get("enabled", True)),
                "muted": muted,
                "quiet_paused": quiet_paused,
                "stream_open": self.stream_open,
                "mode": self.mode,
                "conversation_active": self.conversation_active,
                "engine": self.wake_engine.name,
                "wake_count": self.wake_count,
                "false_trigger_count": self.false_trigger_count,
                "last_wake": self.last_wake,
                "error": self.last_error,
            }
        )

    def get_status(self) -> dict[str, Any]:
        cfg = load_config()
        hf = cfg.get("hands_free", {})
        muted = bool(hf.get("muted", False))
        quiet_paused = bool(hf.get("pause_in_quiet_hours", True)) and _is_quiet_hours_now(cfg)
        return {
            "enabled": bool(hf.get("enabled", True)),
            "muted": muted,
            "quiet_paused": quiet_paused,
            "stream_open": self.stream_open,
            "mode": self.mode,
            "conversation_active": self.conversation_active,
            "engine": self.wake_engine.name,
            "wake_count": self.wake_count,
            "false_trigger_count": self.false_trigger_count,
            "last_wake": self.last_wake,
            "natural_interruption": bool(hf.get("natural_interruption", True)),
            "natural_interruption_sensitivity": float(hf.get("natural_interruption_sensitivity", 0.55)),
            "last_natural_decision": self.last_natural_decision,
            "error": self.last_error,
        }

    def _should_open_stream(self) -> tuple[bool, str]:
        cfg = load_config()
        hf = cfg.get("hands_free", {})
        if not hf.get("enabled", True):
            return False, "disabled"
        if hf.get("muted", False):
            return False, "muted"
        if hf.get("pause_in_quiet_hours", True) and _is_quiet_hours_now(cfg):
            return False, "quiet_hours"
        return True, "wake"

    def _open_mic_stream(self) -> None:
        if self._stream is not None:
            return
        try:
            import sounddevice as sd

            def _audio_cb(indata, _frames, _time_info, _status) -> None:
                try:
                    self._frame_queue.put_nowait(bytes(indata))
                except queue.Full:
                    pass

            stream = sd.RawInputStream(
                samplerate=SAMPLE_RATE,
                channels=CHANNELS,
                dtype="int16",
                blocksize=FRAME_SAMPLES,
                callback=_audio_cb,
            )
            stream.start()
            self._stream = stream
            self.last_error = None
        except Exception as exc:
            self._stream = None
            self.last_error = str(exc)

    def _close_mic_stream(self) -> None:
        stream = self._stream
        self._stream = None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass
        # Drain queued frames so stale audio is never processed after unmuting
        while not self._frame_queue.empty():
            try:
                self._frame_queue.get_nowait()
            except queue.Empty:
                break

    def start(self, open_stream: bool = True) -> None:
        with self._lock:
            if self._running:
                return
            self.wake_engine.load()
            self.refresh_config(open_stream=open_stream)
            self._running = True
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="jet-wake-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._close_mic_stream()
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=2.0)
        self.wake_engine.close()

    def refresh_config(self, open_stream: bool = True) -> None:
        with self._lock:
            cfg = load_config()
            barge_only = self._tts_active or self._executing_active
            self.wake_engine.update_phrases(cfg.get("wake_phrases", []), barge_in_only=barge_only)
            should_run, reason = self._should_open_stream()
            if not should_run:
                self._close_mic_stream()
                self.conversation_active = False
                self.mode = reason
            else:
                if open_stream:
                    self._open_mic_stream()
                if self.mode in ("muted", "quiet_hours", "disabled"):
                    self.mode = "barge_in" if barge_only else "wake"
            self._emit_status()

    def set_muted(self, muted: bool) -> dict[str, Any]:
        from core.config import update_config

        update_config({"hands_free": {"muted": bool(muted)}})
        with self._lock:
            if muted:
                self._close_mic_stream()
                self.conversation_active = False
                self._cmd_frames.clear()
                self.mode = "muted"
                self.on_event({"type": "state", "state": "idle", "step": "Mic muted"})
            else:
                self.wake_engine.reset()
                self.refresh_config(open_stream=True)
                self.on_event({"type": "state", "state": "idle", "step": ""})
            self._emit_status()
            return self.get_status()

    def notify_activity(
        self,
        tts_active: bool | None = None,
        executing_active: bool | None = None,
        now_ts: float | None = None,
        spoken_text: str = "",
    ) -> None:
        with self._lock:
            prev_barge = self._tts_active or self._executing_active
            if tts_active is not None:
                if tts_active:
                    self._natural_detector.reset()
                    self._tts_spoken_has_stop = "stop" in str(spoken_text or "").lower().split()
                elif self._tts_active and not tts_active:
                    base_t = now_ts if now_ts is not None else time.monotonic()
                    self._tts_cooldown_until = base_t + 0.45
                    self._tts_echo_rms = 180.0
                    self._tts_spoken_has_stop = False
                self._tts_active = bool(tts_active)
            if executing_active is not None:
                self._executing_active = bool(executing_active)

            now_barge = self._tts_active or self._executing_active
            if now_barge != prev_barge:
                cfg = load_config()
                self.wake_engine.update_phrases(cfg.get("wake_phrases", []), barge_in_only=now_barge)
                if now_barge and self.mode not in ("muted", "quiet_hours", "disabled"):
                    self.mode = "barge_in"
                elif not now_barge and self.mode == "barge_in":
                    self.mode = "wake"
                self._emit_status()

    def enter_conversation_mode(self, now_ts: float | None = None) -> None:
        with self._lock:
            should_run, reason = self._should_open_stream()
            if not should_run:
                self.mode = reason
                self.conversation_active = False
                self._emit_status()
                return

            cfg = load_config()
            hf = cfg.get("hands_free", {})
            self.conversation_active = True
            self.mode = "wait_command"
            self._wait_started_ts = now_ts if now_ts is not None else time.monotonic()
            self._wait_timeout_sec = float(hf.get("conversation_window_sec", 20.0))
            self._cmd_frames.clear()
            self._speech_frames = 0
            self._silence_frames = 0
            self.on_event({"type": "state", "state": "listening", "step": "Listening for follow-up..."})
            self._emit_status()

    def mark_processing_done(
        self,
        cancelled: bool = False,
        end_conversation: bool = False,
        now_ts: float | None = None,
        listen_next: bool = False,
    ) -> None:
        with self._lock:
            self._tts_active = False
            self._executing_active = False
            if self.mode in ("wait_command", "recording"):
                return
            cfg = load_config()
            self.wake_engine.update_phrases(cfg.get("wake_phrases", []), barge_in_only=False)
            self.wake_engine.reset()
            if listen_next:
                self.enter_conversation_mode(now_ts=now_ts)
            elif cancelled or end_conversation:
                self.conversation_active = False
                should_run, reason = self._should_open_stream()
                self.mode = reason if not should_run else "wake"
                self.on_event({"type": "state", "state": "idle", "step": ""})
                self._emit_status()
            else:
                self.enter_conversation_mode(now_ts=now_ts)

    def _speech_threshold(self) -> float:
        return max(340.0, min(2600.0, self._noise_rms * 2.5))

    def _update_noise_floor(self, rms: float) -> None:
        if rms < self._speech_threshold():
            self._noise_rms = 0.96 * self._noise_rms + 0.04 * max(40.0, min(900.0, rms))

    def _worker_loop(self) -> None:
        while self._running:
            try:
                frame = self._frame_queue.get(timeout=0.5)
            except queue.Empty:
                # Check periodic quiet-hours or wait timeout even if mic callback paused
                self._check_timeouts(time.monotonic())
                continue
            self.process_pcm_frame(frame, timestamp=time.monotonic())

    def _check_timeouts(self, now: float) -> None:
        with self._lock:
            if self.mode == "wait_command" and (now - self._wait_started_ts) >= self._wait_timeout_sec:
                was_conv = self.conversation_active
                self.conversation_active = False
                self.mode = "wake"
                self._cmd_frames.clear()
                self.wake_engine.reset()
                if not was_conv:
                    self.false_trigger_count += 1
                    self.memory.log_action(
                        "wake_no_command",
                        {"last_wake": self.last_wake},
                        {"action": "quiet_idle_return"},
                        success=True,
                        source="wake",
                    )
                self.on_event({"type": "state", "state": "idle", "step": ""})
                self._emit_status()

    def process_pcm_frame(self, pcm16_bytes: bytes, timestamp: float | None = None) -> dict[str, Any] | None:
        """
        Process one 100 ms 16 kHz mono PCM16 audio frame.
        Returns a small dict describing any event triggered (for deterministic testing).
        """
        now = timestamp if timestamp is not None else time.monotonic()
        rms = pcm16_rms(pcm16_bytes)

        with self._lock:
            cfg = load_config()
            hf = cfg.get("hands_free", {})
            if hf.get("muted", False) or not hf.get("enabled", True):
                return None

            self._pre_roll.append(pcm16_bytes)
            self._recent_rms.append(rms)
            peak_rms = max(self._recent_rms) if self._recent_rms else rms

            # 1. Barge-in mode during TTS / execution (detect "Jet stop", "stop", or enabled wake phrases with echo suppression)
            if self.mode == "barge_in" or self._tts_active or self._executing_active:
                # V3.1 natural interruption: speaking over TTS stops it and the
                # utterance itself becomes the next command (pre-roll preserved).
                if (self._tts_active and bool(hf.get("natural_interruption", True))
                        and now >= self._natural_cooldown_until):
                    self._natural_detector.sensitivity = max(
                        0.0, min(1.0, float(hf.get("natural_interruption_sensitivity", 0.55))))
                    decision = self._natural_detector.feed(rms, self._tts_echo_rms)
                    if decision is not None:
                        # Owner-voice guard when enrolled: verify onset audio;
                        # explicit rejection (other voice/TV) does not interrupt.
                        speaker_ok = True
                        if self.speaker_verifier is not None:
                            try:
                                onset_wav = pcm16_to_wav_bytes(list(self._pre_roll))
                                ver = self.speaker_verifier.verify_audio_bytes(
                                    onset_wav, input_format="wav", source="natural_barge_in")
                                self.last_speaker_check = ver
                                # Only an explicit enrolled rejection blocks; not-enrolled passes.
                                if ver.get("enrolled") and not ver.get("accepted", True):
                                    speaker_ok = False
                                    decision = {**decision, "event": "natural_barge_rejected",
                                                "reason": "speaker_rejected", "speaker": ver}
                            except Exception:
                                speaker_ok = True
                        self.last_natural_decision = decision
                        self.memory.log_action(
                            decision["event"], decision,
                            {"cancelled": speaker_ok, "listen_after": speaker_ok},
                            success=speaker_ok, source="wake")
                        if not speaker_ok:
                            self._natural_cooldown_until = now + 1.5
                            return {"event": "natural_barge_rejected", "decision": decision}
                        self._tts_active = False
                        self._executing_active = False
                        self._tts_cooldown_until = 0.0
                        self.conversation_active = True
                        self.mode = "recording"  # capture utterance from pre-roll
                        self._cmd_frames = list(self._pre_roll)
                        self._speech_frames = decision.get("frames", 3)
                        self._silence_frames = 0
                        self.wake_engine.update_phrases(cfg.get("wake_phrases", []), barge_in_only=False)
                        self.wake_engine.reset()
                        self.on_event({"type": "state", "state": "listening",
                                       "step": "Listening..."})
                        self._emit_status()
                        self.on_barge_in_stop()  # server cancels TTS/task; recording mode preserved
                        return {"event": "natural_barge_in", "decision": decision}
                    elif self._natural_detector.last_decision.get("event") == "natural_barge_rejected":
                        self.last_natural_decision = self._natural_detector.last_decision
                det = self.wake_engine.process_frame(pcm16_bytes, rms=peak_rms, timestamp=now)
                if det and det.is_barge_in:
                    phrase_l = det.phrase.lower()
                    is_stop_cmd = phrase_l in ("stop", "jet stop")
                    if phrase_l == "stop" and self._tts_active:
                        req_rms = max(800.0, self._tts_echo_rms * 1.65) if self._tts_spoken_has_stop else max(520.0, self._tts_echo_rms * 1.45)
                        if peak_rms < req_rms:
                            return None
                    elif not is_stop_cmd and self._tts_active:
                        if peak_rms < max(580.0, self._tts_echo_rms * 1.45):
                            return None

                    ev_name = "barge_in_stop" if is_stop_cmd else "barge_in_wake"
                    self.memory.log_action(
                        ev_name,
                        {"phrase": det.phrase, "confidence": det.confidence, "peak_rms": round(peak_rms, 1)},
                        {"cancelled": True, "listen_after": True},
                        success=True,
                        source="wake",
                    )
                    self._tts_active = False
                    self._executing_active = False
                    self._tts_cooldown_until = 0.0
                    self.conversation_active = is_stop_cmd
                    self.mode = "wait_command"
                    self._wait_started_ts = now
                    self._wait_timeout_sec = float(
                        hf.get("conversation_window_sec", 20.0) if is_stop_cmd else hf.get("no_command_timeout_sec", 5.0)
                    )
                    self._cmd_frames.clear()
                    self._speech_frames = 0
                    self._silence_frames = 0
                    self.wake_engine.update_phrases(cfg.get("wake_phrases", []), barge_in_only=False)
                    self.wake_engine.reset()
                    self.on_event(
                        {
                            "type": "state",
                            "state": "listening",
                            "step": "Stopped — listening..." if is_stop_cmd else f"Listening ({det.phrase})...",
                        }
                    )
                    self._emit_status()
                    if not is_stop_cmd and self.on_barge_in_wake is not None:
                        self.on_barge_in_wake(det.phrase)
                    else:
                        self.on_barge_in_stop()
                    return {"event": ev_name, "phrase": det.phrase, "confidence": det.confidence}
                if self._tts_active and 0 < rms < self._natural_detector.threshold(self._tts_echo_rms):
                    self._tts_echo_rms = 0.90 * self._tts_echo_rms + 0.10 * min(2000.0, rms)
                return None

            # Suppress self-triggering during short post-TTS echo tail
            if now < self._tts_cooldown_until:
                return None

            # 2. Wake listening mode (offline only, 0 cloud calls)
            if self.mode == "wake":
                self._update_noise_floor(rms)
                det = self.wake_engine.process_frame(pcm16_bytes, rms=peak_rms, timestamp=now)
                if det and not det.is_barge_in:
                    self.wake_count += 1
                    self.last_wake = {
                        "phrase": det.phrase,
                        "confidence": det.confidence,
                        "engine": det.engine,
                        "timestamp": datetime.now().isoformat(timespec="seconds"),
                    }
                    self.memory.log_action(
                        "wake_detected",
                        {"phrase": det.phrase, "confidence": det.confidence, "engine": det.engine},
                        {"raw_text": det.raw_text},
                        success=True,
                        source="wake",
                    )
                    self.conversation_active = False
                    self.mode = "wait_command"
                    self._wait_started_ts = now
                    self._wait_timeout_sec = float(hf.get("no_command_timeout_sec", 5.0))
                    self._cmd_frames.clear()
                    self._speech_frames = 0
                    self._silence_frames = 0
                    self.on_event(
                        {
                            "type": "wake_detected",
                            "phrase": det.phrase,
                            "confidence": det.confidence,
                            "play_chime": bool(hf.get("chime_enabled", True)),
                        }
                    )
                    self.on_event({"type": "state", "state": "listening", "step": f"Listening ({det.phrase})..."})
                    self._emit_status()
                    return {"event": "wake_detected", "phrase": det.phrase, "confidence": det.confidence}
                return None

            # 3. Wait for command speech onset (5s after wake, 20s in conversation)
            if self.mode == "wait_command":
                if (now - self._wait_started_ts) >= self._wait_timeout_sec:
                    self._check_timeouts(now)
                    return {"event": "wait_timeout"}

                thresh = self._speech_threshold()
                if rms >= thresh:
                    self.mode = "recording"
                    self._cmd_frames = list(self._pre_roll)
                    self._speech_frames = 1
                    self._silence_frames = 0
                    self._emit_status()
                    return {"event": "speech_started", "rms": round(rms, 1)}
                else:
                    self._update_noise_floor(rms)
                return None

            # 4. Recording command with VAD (~1.2s trailing silence, max 30s)
            if self.mode == "recording":
                self._cmd_frames.append(pcm16_bytes)
                thresh = self._speech_threshold()
                if rms >= thresh:
                    self._speech_frames += 1
                    self._silence_frames = 0
                else:
                    self._silence_frames += 1

                total_sec = len(self._cmd_frames) * FRAME_SEC
                silence_sec = self._silence_frames * FRAME_SEC
                target_silence = float(hf.get("vad_silence_sec", 1.2))
                max_sec = float(hf.get("max_command_sec", 30.0))

                if (self._speech_frames >= 2 and silence_sec >= target_silence) or total_sec >= max_sec:
                    wav_bytes = pcm16_to_wav_bytes(self._cmd_frames)
                    in_conv = self.conversation_active
                    self._cmd_frames = []
                    self._speech_frames = 0
                    self._silence_frames = 0

                    if self.speaker_verifier is not None:
                        ver = self.speaker_verifier.verify_audio_bytes(wav_bytes, input_format="wav", source="handsfree")
                        self.last_speaker_check = ver
                        if not ver.get("accepted", True):
                            self.conversation_active = False
                            should_run, reason = self._should_open_stream()
                            self.mode = reason if not should_run else "wake"
                            self.wake_engine.reset()
                            self.on_event({"type": "state", "state": "idle", "step": ""})
                            self._emit_status()
                            return {"event": "speaker_rejected", "verification": ver}

                    self.mode = "processing"
                    self.on_event({"type": "state", "state": "thinking", "step": "Transcribing command..."})
                    self._emit_status()
                    self.on_command_audio(wav_bytes, round(total_sec, 2), in_conv)
                    return {"event": "command_captured", "duration_sec": round(total_sec, 2), "in_conversation": in_conv}
                if self._speech_frames < 2 and silence_sec >= max(target_silence, 1.5):
                    # Transient cough/click (<200ms); return to wait_command rather than hanging 30s
                    self._cmd_frames = []
                    self._speech_frames = 0
                    self._silence_frames = 0
                    self.mode = "wait_command"
                    self._emit_status()
                    return {"event": "transient_noise_ignored"}
                return None

        return None
