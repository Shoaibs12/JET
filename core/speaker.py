"""Local ONNX owner speaker verification & 5-phrase enrollment via sherpa-onnx (CPU, <=4 threads)."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import threading
import time
from typing import Any

import numpy as np
import psutil

from core.config import BASE_DIR, apply_thread_limits, load_config
from core.memory import MemoryStore

SAMPLE_RATE = 16000
MEMORY_STATE_KEY = "owner_voice_embedding"
MIN_VERIFY_SEC = 0.35
MIN_ENROLL_SEC = 0.70

DEFAULT_SPEAKER_MODEL_PATH = (
    BASE_DIR / "models" / "speaker" / "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
)

ENROLLMENT_PHRASES: list[str] = [
    "Hey Jet, open my daily briefing",
    "Okay Jet, what's the weather today",
    "Read me the latest document in Downloads",
    "Close the current browser tab",
    "Good morning Jet, all systems online",
]


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    """Compute cosine similarity between two 1-D float vectors."""
    na = float(np.linalg.norm(a))
    nb = float(np.linalg.norm(b))
    if na <= 1e-8 or nb <= 1e-8:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


class OwnerVoiceVerifier:
    """Manages local 5-phrase enrollment, ONNX speaker embedding extraction, and owner verification."""

    def __init__(self, memory: MemoryStore) -> None:
        self.memory = memory
        self._lock = threading.RLock()
        self._extractor: Any = None
        self._extractor_model_path: str = ""
        self._load_rss_delta_mb: float = 0.0
        self._last_latency_ms: float = 0.0
        self._last_error: str = ""
        self._pending_sessions: dict[str, dict[int, np.ndarray]] = {}

    def _get_sv_config(self) -> dict[str, Any]:
        cfg = load_config()
        sv = cfg.get("speaker_verification") or {}
        return {
            "enabled": bool(sv.get("enabled", True)),
            "mode": sv.get("mode", "owner_only") if sv.get("mode") in ("owner_only", "anyone") else "owner_only",
            "threshold": float(sv.get("threshold", 0.62)),
            "model_path": str(sv.get("model_path", "models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx")),
            "cpu_threads": min(4, int(cfg.get("cpu_threads", 4))),
        }

    def resolve_model_path(self) -> Path:
        raw = self._get_sv_config()["model_path"]
        p = Path(raw)
        if not p.is_absolute():
            p = BASE_DIR / p
        return p

    def is_package_installed(self) -> bool:
        return importlib.util.find_spec("sherpa_onnx") is not None

    def is_model_ready(self) -> bool:
        if not self.is_package_installed():
            return False
        mp = self.resolve_model_path()
        try:
            return mp.is_file() and mp.stat().st_size > 1_000_000
        except OSError:
            return False

    def is_model_loaded(self) -> bool:
        return self._extractor is not None

    def _get_extractor(self) -> Any:
        sv = self._get_sv_config()
        mp = self.resolve_model_path()
        mp_str = str(mp)
        with self._lock:
            if self._extractor is not None and self._extractor_model_path == mp_str:
                return self._extractor
            if not self.is_package_installed():
                raise RuntimeError("sherpa-onnx package is not installed.")
            if not mp.is_file() or mp.stat().st_size < 1_000_000:
                raise RuntimeError(f"Speaker ONNX model not ready at {mp}.")

            threads = min(4, int(sv["cpu_threads"]))
            apply_thread_limits(threads)
            rss_before = psutil.Process().memory_info().rss / (1024 * 1024)

            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=mp_str,
                num_threads=threads,
                debug=False,
                provider="cpu",
            )
            if not cfg.validate():
                raise RuntimeError(f"Invalid SpeakerEmbeddingExtractorConfig for {mp_str}")
            extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            rss_after = psutil.Process().memory_info().rss / (1024 * 1024)

            self._extractor = extractor
            self._extractor_model_path = mp_str
            self._load_rss_delta_mb = round(max(0.0, rss_after - rss_before), 1)
            self._last_error = ""
            return self._extractor

    def get_enrolled_profile(self) -> dict[str, Any] | None:
        raw = self.memory.get_state(MEMORY_STATE_KEY)
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except Exception:
            return None
        if not isinstance(data, dict) or not isinstance(data.get("embedding"), list) or not data["embedding"]:
            return None
        return data

    def is_enrolled(self) -> bool:
        return self.get_enrolled_profile() is not None

    def get_status(self) -> dict[str, Any]:
        sv = self._get_sv_config()
        profile = self.get_enrolled_profile()
        enrolled = profile is not None
        gate_active = bool(sv["enabled"] and sv["mode"] == "owner_only" and enrolled)
        return {
            "package_installed": self.is_package_installed(),
            "model_ready": self.is_model_ready(),
            "model_loaded": self.is_model_loaded(),
            "model_path": str(self.resolve_model_path()),
            "enrolled": enrolled,
            "enrolled_at": profile.get("enrolled_at") if profile else None,
            "phrase_count": profile.get("phrase_count", 0) if profile else 0,
            "embedding_dim": profile.get("dim", 0) if profile else 0,
            "consistency_score": profile.get("consistency_score") if profile else None,
            "mode": sv["mode"],
            "enabled": sv["enabled"],
            "effective_owner_gate_active": gate_active,
            "threshold": sv["threshold"],
            "load_rss_delta_mb": self._load_rss_delta_mb,
            "last_latency_ms": self._last_latency_ms,
            "last_error": self._last_error,
            "enrollment_phrases": list(ENROLLMENT_PHRASES),
        }

    def decode_to_float16k(self, audio_bytes: bytes, input_format: str = "auto") -> np.ndarray:
        """Decode PCM16 bytes or encoded container audio (WAV/WebM/MP3) into 16kHz float32 mono array."""
        if not audio_bytes:
            return np.zeros(0, dtype=np.float32)
        fmt = str(input_format or "auto").strip().lower()
        if fmt == "pcm16":
            usable = len(audio_bytes) - (len(audio_bytes) % 2)
            if usable <= 0:
                return np.zeros(0, dtype=np.float32)
            return np.ascontiguousarray(
                np.frombuffer(audio_bytes[:usable], dtype=np.int16).astype(np.float32) / 32768.0
            )
        from core.voice import _decode_audio_16k_mono

        arr = _decode_audio_16k_mono(audio_bytes)
        return np.ascontiguousarray(arr.astype(np.float32))

    def compute_embedding(self, samples: np.ndarray, min_duration_sec: float = MIN_VERIFY_SEC) -> tuple[np.ndarray, float]:
        """Extract normalized float32 speaker embedding from 16kHz mono float32 waveform."""
        min_samples = int(SAMPLE_RATE * min_duration_sec)
        if samples is None or len(samples) < min_samples:
            dur = len(samples) / SAMPLE_RATE if samples is not None else 0.0
            raise ValueError(f"Audio clip too short ({dur:.2f}s; need at least {min_duration_sec:.2f}s).")

        rms = float(np.sqrt(np.mean(np.square(samples))))
        if rms < 0.003:
            raise ValueError("Audio clip appears silent or too quiet for voice verification.")

        t0 = time.perf_counter()
        extractor = self._get_extractor()
        stream = extractor.create_stream()
        arr = np.ascontiguousarray(samples, dtype=np.float32)
        stream.accept_waveform(SAMPLE_RATE, arr)
        stream.input_finished()
        if not extractor.is_ready(stream):
            raise RuntimeError("Speaker embedding extractor stream was not ready for this audio segment.")
        vec = np.array(extractor.compute(stream), dtype=np.float32)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-8:
            raise RuntimeError("Extracted speaker embedding had zero norm.")
        vec = vec / norm
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._last_latency_ms = round(elapsed_ms, 1)
        return vec, elapsed_ms

    def _finalize_embedding_vectors(self, vectors: list[np.ndarray]) -> dict[str, Any]:
        """Average and normalize 5 enrollment vectors into a single stored voiceprint (no audio retained)."""
        if len(vectors) < len(ENROLLMENT_PHRASES):
            raise ValueError(f"Expected {len(ENROLLMENT_PHRASES)} phrase embeddings, got {len(vectors)}.")

        stacked = np.stack([v / max(1e-8, float(np.linalg.norm(v))) for v in vectors], axis=0)
        centroid = np.mean(stacked, axis=0)
        c_norm = float(np.linalg.norm(centroid))
        if c_norm <= 1e-8:
            raise RuntimeError("Failed to compute non-zero owner voice centroid.")
        centroid = centroid / c_norm

        sims = [cosine_similarity(v, centroid) for v in stacked]
        consistency = round(float(sum(sims) / len(sims)), 4)

        now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        payload = {
            "embedding": [round(float(x), 6) for x in centroid.tolist()],
            "dim": int(centroid.shape[0]),
            "phrase_count": len(vectors),
            "consistency_score": consistency,
            "enrolled_at": now_iso,
            "model": self.resolve_model_path().name,
        }
        self.memory.set_state(MEMORY_STATE_KEY, json.dumps(payload))
        self.memory.log_action(
            "speaker_enrolled",
            {"phrase_count": len(vectors), "dim": payload["dim"], "model": payload["model"]},
            {"ok": True, "consistency_score": consistency},
            success=True,
            source="speaker",
        )
        return payload

    def enroll_session_add_phrase(
        self,
        session_id: str,
        phrase_index: int,
        audio_bytes: bytes,
        input_format: str = "auto",
    ) -> dict[str, Any]:
        """Compute embedding for 1 of 5 enrollment phrases in memory, discard audio immediately, save on 5/5."""
        idx = int(phrase_index)
        if idx < 0 or idx >= len(ENROLLMENT_PHRASES):
            return {"ok": False, "message": f"Invalid phrase_index {idx}; expected 0..{len(ENROLLMENT_PHRASES) - 1}."}

        try:
            samples = self.decode_to_float16k(audio_bytes, input_format=input_format)
            vec, elapsed_ms = self.compute_embedding(samples, min_duration_sec=MIN_ENROLL_SEC)
        except Exception as exc:
            self._last_error = str(exc)
            return {"ok": False, "message": str(exc)}
        finally:
            # Help drop decoded PCM reference immediately; raw audio is never persisted
            audio_bytes = b""

        with self._lock:
            bucket = self._pending_sessions.setdefault(session_id or "default", {})
            bucket[idx] = vec
            completed_indices = sorted(bucket.keys())
            completed_count = len(completed_indices)
            if completed_count >= len(ENROLLMENT_PHRASES):
                ordered_vecs = [bucket[i] for i in completed_indices[: len(ENROLLMENT_PHRASES)]]
                profile = self._finalize_embedding_vectors(ordered_vecs)
                self._pending_sessions.pop(session_id or "default", None)
                return {
                    "ok": True,
                    "completed": True,
                    "phrase_index": idx,
                    "completed_count": len(ENROLLMENT_PHRASES),
                    "total_required": len(ENROLLMENT_PHRASES),
                    "latency_ms": round(elapsed_ms, 1),
                    "profile": {k: v for k, v in profile.items() if k != "embedding"},
                    "status": self.get_status(),
                    "message": "Owner voiceprint enrolled locally from 5 phrases.",
                }

        return {
            "ok": True,
            "completed": False,
            "phrase_index": idx,
            "completed_count": completed_count,
            "total_required": len(ENROLLMENT_PHRASES),
            "latency_ms": round(elapsed_ms, 1),
            "message": f"Phrase {completed_count}/{len(ENROLLMENT_PHRASES)} encoded locally.",
        }

    def enroll_audio_clips(self, clips: list[tuple[bytes, str]]) -> dict[str, Any]:
        """Batch enrollment from 5 (audio_bytes, format) tuples; never stores raw audio."""
        if len(clips) < len(ENROLLMENT_PHRASES):
            return {"ok": False, "message": f"Need {len(ENROLLMENT_PHRASES)} clips, got {len(clips)}."}
        vectors: list[np.ndarray] = []
        latencies: list[float] = []
        for idx, (blob, fmt) in enumerate(clips[: len(ENROLLMENT_PHRASES)]):
            samples = self.decode_to_float16k(blob, input_format=fmt)
            vec, ms = self.compute_embedding(samples, min_duration_sec=MIN_ENROLL_SEC)
            vectors.append(vec)
            latencies.append(ms)
        profile = self._finalize_embedding_vectors(vectors)
        return {
            "ok": True,
            "completed": True,
            "avg_latency_ms": round(sum(latencies) / len(latencies), 1),
            "profile": {k: v for k, v in profile.items() if k != "embedding"},
            "status": self.get_status(),
        }

    def verify_audio_bytes(
        self,
        audio_bytes: bytes,
        input_format: str = "pcm16",
        source: str = "hands_free",
    ) -> dict[str, Any]:
        """Verify clip against enrolled owner embedding when mode == 'owner_only'."""
        sv = self._get_sv_config()
        profile = self.get_enrolled_profile()
        threshold = float(sv["threshold"])

        if not sv["enabled"] or sv["mode"] != "owner_only" or profile is None:
            return {
                "accepted": True,
                "bypassed": True,
                "enrolled": profile is not None,
                "mode": sv["mode"],
                "score": None,
                "threshold": threshold,
                "latency_ms": 0.0,
                "reason": "verification_not_active",
            }

        try:
            samples = self.decode_to_float16k(audio_bytes, input_format=input_format)
            probe_vec, elapsed_ms = self.compute_embedding(samples, min_duration_sec=MIN_VERIFY_SEC)
            owner_vec = np.array(profile["embedding"], dtype=np.float32)
            score = cosine_similarity(probe_vec, owner_vec)
            accepted = score >= threshold
            result = {
                "accepted": bool(accepted),
                "bypassed": False,
                "enrolled": True,
                "mode": sv["mode"],
                "score": round(score, 4),
                "threshold": threshold,
                "latency_ms": round(elapsed_ms, 1),
                "source": source,
                "reason": "matched" if accepted else "below_threshold",
            }
            if not accepted:
                self.memory.log_action(
                    "speaker_rejected",
                    {"source": source, "score": result["score"], "threshold": threshold},
                    result,
                    success=False,
                    source="speaker",
                )
            return result
        except Exception as exc:
            self._last_error = str(exc)
            result = {
                "accepted": False,
                "bypassed": False,
                "enrolled": True,
                "mode": sv["mode"],
                "score": 0.0,
                "threshold": threshold,
                "latency_ms": 0.0,
                "source": source,
                "reason": f"verification_error: {exc}",
            }
            self.memory.log_action(
                "speaker_rejected",
                {"source": source, "error": str(exc), "threshold": threshold},
                result,
                success=False,
                source="speaker",
            )
            return result

    def clear_enrollment_session(self, session_id: str = "default") -> None:
        with self._lock:
            self._pending_sessions.pop(session_id, None)

    def delete_voiceprint(self) -> dict[str, Any]:
        with self._lock:
            self._pending_sessions.clear()
            existed = self.is_enrolled()
            self.memory.set_state(MEMORY_STATE_KEY, "")
            self.memory.log_action(
                "speaker_deleted",
                {"existed": existed},
                {"ok": True},
                success=True,
                source="speaker",
            )
            return {"ok": True, "existed": existed, "status": self.get_status()}
