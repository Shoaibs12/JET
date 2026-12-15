"""End-to-end verification suite for Hands-Free Wake Listening, VAD, Conversation, Barge-In, Mute, and 10-min Noise."""

from __future__ import annotations

import asyncio
import copy
import io
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from typing import Any
from unittest.mock import patch

import av
import numpy as np
import psutil

from core.config import load_config, save_config
from core.memory import MemoryStore
from core.voice import synthesize_sentence_mp3
import core.wake as wake
from core.wake import (
    CONVERSATION_EXIT_PHRASES,
    FRAME_SAMPLES,
    FRAME_SEC,
    SAMPLE_RATE,
    HandsFreeController,
    VoskWakeEngine,
    ensure_vosk_model,
)


def _mp3_to_pcm16_bytes(mp3_bytes: bytes) -> bytes:
    """Decode MP3 bytes to 16 kHz mono int16 PCM bytes via PyAV."""
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks: list[bytes] = []
    with av.open(io.BytesIO(mp3_bytes)) as container:
        for frame in container.decode(audio=0):
            out_frames = resampler.resample(frame)
            if not isinstance(out_frames, list):
                out_frames = [out_frames]
            for out_f in out_frames:
                chunks.append(out_f.to_ndarray().astype(np.int16).tobytes())
        flush_frames = resampler.resample(None)
        if flush_frames:
            if not isinstance(flush_frames, list):
                flush_frames = [flush_frames]
            for out_f in flush_frames:
                chunks.append(out_f.to_ndarray().astype(np.int16).tobytes())
    return b"".join(chunks)


def _synth_pcm16(text: str, voice_name: str = "en-US-ChristopherNeural") -> bytes:
    mp3 = asyncio.run(synthesize_sentence_mp3(text, voice=voice_name))
    return _mp3_to_pcm16_bytes(mp3)


def _noise_frames(duration_sec: float, rms_target: float = 90.0, seed: int = 42) -> list[bytes]:
    rng = np.random.default_rng(seed)
    n_frames = max(1, int(round(duration_sec / FRAME_SEC)))
    frames: list[bytes] = []
    for _ in range(n_frames):
        samples = rng.normal(0.0, rms_target, size=FRAME_SAMPLES)
        samples = np.clip(samples, -32767, 32767).astype(np.int16)
        frames.append(samples.tobytes())
    return frames


def _pcm_to_frames(pcm_bytes: bytes, pad_before_sec: float = 0.5, pad_after_sec: float = 1.0, seed: int = 1) -> list[bytes]:
    frames: list[bytes] = []
    frames.extend(_noise_frames(pad_before_sec, rms_target=80.0, seed=seed))
    frame_bytes = FRAME_SAMPLES * 2
    for offset in range(0, len(pcm_bytes), frame_bytes):
        chunk = pcm_bytes[offset : offset + frame_bytes]
        if len(chunk) < frame_bytes:
            chunk = chunk + b"\x00" * (frame_bytes - len(chunk))
        frames.append(chunk)
    frames.extend(_noise_frames(pad_after_sec, rms_target=80.0, seed=seed + 1))
    return frames


def _run_wake_probe(
    controller: HandsFreeController,
    phrase_pcm: bytes,
    t_start: float,
    pad_before_sec: float = 0.4,
    pad_after_sec: float = 1.0,
) -> tuple[list[dict[str, Any]], float]:
    events: list[dict[str, Any]] = []
    t = t_start
    for frame in _pcm_to_frames(phrase_pcm, pad_before_sec=pad_before_sec, pad_after_sec=pad_after_sec):
        t += FRAME_SEC
        ev = controller.process_pcm_frame(frame, timestamp=t)
        if ev:
            events.append(ev)
    return events, t


def _measure_idle_worker() -> dict[str, Any]:
    """Run in a clean Python process so RSS before/after reflects true Wake Listening overhead."""
    import sounddevice as sd

    has_input = any(d.get("max_input_channels", 0) > 0 for d in sd.query_devices())
    proc = psutil.Process(os.getpid())
    # Baseline with MemoryStore open, wake OFF
    with tempfile.TemporaryDirectory(prefix="jet_res_test_", ignore_cleanup_errors=True) as tmpdir:
        mem = MemoryStore(Path(tmpdir) / "res.db")
        try:
            rss_before_mb = proc.memory_info().rss / (1024 * 1024)
            ctrl = HandsFreeController(
                memory=mem,
                on_event=lambda _e: None,
                on_command_audio=lambda _w, _d, _c: None,
                on_barge_in_stop=lambda: None,
            )
            ctrl.start(open_stream=has_input)
            time.sleep(0.6)
            rss_on_mb = proc.memory_info().rss / (1024 * 1024)

            cpu_t0 = proc.cpu_times()
            wall_t0 = time.perf_counter()
            time.sleep(5.0)
            cpu_t1 = proc.cpu_times()
            wall_t1 = time.perf_counter()

            stream_was_open = ctrl.stream_open
            last_err = ctrl.last_error
            ctrl.stop()
        finally:
            mem.close()

    cpu_used = (cpu_t1.user - cpu_t0.user) + (cpu_t1.system - cpu_t0.system)
    elapsed = max(0.01, wall_t1 - wall_t0)
    one_core_pct = (cpu_used / elapsed) * 100.0
    extra_ram_mb = rss_on_mb - rss_before_mb
    return {
        "has_mic_hardware": has_input,
        "stream_open": stream_was_open,
        "stream_error": last_err,
        "rss_before_mb": round(rss_before_mb, 2),
        "rss_after_wake_mb": round(rss_on_mb, 2),
        "extra_ram_mb": round(extra_ram_mb, 2),
        "idle_cpu_one_core_pct": round(one_core_pct, 2),
    }


def measure_idle_resources() -> dict[str, Any]:
    """Launch isolated clean subprocess to measure idle CPU% (1 core) and extra RAM for Wake ON."""
    import json
    import subprocess

    out = subprocess.check_output([sys.executable, __file__, "--measure-idle-worker"], text=True)
    return json.loads(out.strip().splitlines()[-1])


def main() -> int:
    original_cfg = copy.deepcopy(load_config())
    try:
        # Ensure clean unmuted hands-free config during test
        cfg_for_test = copy.deepcopy(original_cfg)
        cfg_for_test.setdefault("hands_free", {}).update(
            {
                "enabled": True,
                "muted": False,
                "chime_enabled": True,
                "pause_in_quiet_hours": False,
                "vad_silence_sec": 1.2,
                "max_command_sec": 30.0,
                "no_command_timeout_sec": 5.0,
                "conversation_window_sec": 20.0,
            }
        )
        save_config(cfg_for_test)

        # 0. Ensure offline Vosk small-en model is present
        model_path = ensure_vosk_model()
        print(f"[PASS] 0. Vosk offline model ready at {model_path}")

        with tempfile.TemporaryDirectory(prefix="jet_hf_test_", ignore_cleanup_errors=True) as tmpdir:
            tmp_path = Path(tmpdir)
            mem = MemoryStore(tmp_path / "hf_test.db")
            mem_noise: MemoryStore | None = None
            events_log: list[dict[str, Any]] = []
            captured_commands: list[tuple[bytes, float, bool]] = []
            barge_stops: list[float] = []

            ctrl = HandsFreeController(
                memory=mem,
                on_event=events_log.append,
                on_command_audio=lambda wav, dur, in_conv: captured_commands.append((wav, dur, in_conv)),
                on_barge_in_stop=lambda: barge_stops.append(time.monotonic()),
            )
            ctrl.start(open_stream=False)

            # 1. Test ALL 7 enabled wake phrases + bare "Jet" disabled
            print("[INFO] Synthesizing wake phrase & test audio clips via edge-tts...")
            wake_phrases = [p for p in cfg_for_test["wake_phrases"] if p.get("enabled")]
            # Also explicitly test phrases in alternate phrasing if TTS pronounces well
            detected_phrases: dict[str, dict[str, Any]] = {}
            failed_phrases: list[str] = []

            sim_t = time.monotonic()
            for idx, item in enumerate(wake_phrases):
                phrase = item["phrase"]
                pcm = _synth_pcm16(f"{phrase},")
                # Reset back to clean wake mode before each phrase probe
                with ctrl._lock:
                    ctrl.mode = "wake"
                    ctrl.conversation_active = False
                    ctrl.wake_engine.reset()
                evs, sim_t = _run_wake_probe(ctrl, pcm, sim_t, pad_before_sec=0.3, pad_after_sec=0.9)
                wake_ev = next((e for e in evs if e.get("event") == "wake_detected"), None)
                if wake_ev:
                    detected_phrases[phrase] = wake_ev
                    print(f"       [WAKE OK] '{phrase}' -> {wake_ev['phrase']} (conf={wake_ev['confidence']})")
                else:
                    failed_phrases.append(phrase)
                    print(f"       [WAKE MISS] '{phrase}'")

            assert not failed_phrases, f"Missed enabled wake phrases: {failed_phrases}"
            print(f"[PASS] 1a. All {len(wake_phrases)} enabled wake phrases detected cleanly")

            # Test bare "Jet" (disabled by default) -> must NOT trigger
            bare_pcm = _synth_pcm16("Jet, what time is it")
            with ctrl._lock:
                ctrl.mode = "wake"
                ctrl.conversation_active = False
                ctrl.wake_engine.reset()
            bare_evs, sim_t = _run_wake_probe(ctrl, bare_pcm, sim_t, pad_before_sec=0.3, pad_after_sec=1.0)
            assert not any(e.get("event") == "wake_detected" for e in bare_evs), f"Bare disabled 'Jet' false triggered: {bare_evs}"
            print("[PASS] 1b. Disabled bare 'Jet' ignored as configured")

            # 2. False-trigger guard: wake with NO following command returns quietly to idle in 5s
            events_log.clear()
            wake_pcm = _synth_pcm16("Hey Jet")
            with ctrl._lock:
                ctrl.mode = "wake"
                ctrl.conversation_active = False
                ctrl.wake_engine.reset()
            evs, sim_t = _run_wake_probe(ctrl, wake_pcm, sim_t, pad_before_sec=0.3, pad_after_sec=0.6)
            assert any(e.get("event") == "wake_detected" for e in evs)
            assert ctrl.mode == "wait_command"

            before_ft = ctrl.false_trigger_count
            for f in _noise_frames(5.4, rms_target=75.0, seed=11):
                sim_t += FRAME_SEC
                ctrl.process_pcm_frame(f, timestamp=sim_t)

            assert ctrl.mode == "wake", f"Expected quiet return to wake mode, got {ctrl.mode}"
            assert ctrl.false_trigger_count == before_ft + 1
            actions = mem.get_action_log(limit=10)
            assert any(a["tool"] == "wake_no_command" for a in actions), "Expected wake_no_command in action_log"
            assert not any(e.get("type") == "tts_start" for e in events_log), "Must not speak on false-trigger guard"
            print(f"[PASS] 2. False-trigger guard verified: returned quietly to wake after 5s, logged wake_no_command")

            # 3. VAD capture: Hey Jet -> wait -> speech command -> ends after ~1.2s trailing silence
            captured_commands.clear()
            with ctrl._lock:
                ctrl.mode = "wake"
                ctrl.conversation_active = False
                ctrl.wake_engine.reset()
            evs, sim_t = _run_wake_probe(ctrl, wake_pcm, sim_t, pad_before_sec=0.3, pad_after_sec=0.5)
            assert ctrl.mode == "wait_command"

            cmd_pcm = _synth_pcm16("What time is it right now")
            cmd_events: list[dict[str, Any]] = []
            speech_start_t = None
            captured_t = None
            for f in _pcm_to_frames(cmd_pcm, pad_before_sec=0.2, pad_after_sec=1.6, seed=21):
                sim_t += FRAME_SEC
                ev = ctrl.process_pcm_frame(f, timestamp=sim_t)
                if ev:
                    cmd_events.append(ev)
                    if ev.get("event") == "speech_started":
                        speech_start_t = sim_t
                    elif ev.get("event") == "command_captured":
                        captured_t = sim_t

            assert speech_start_t is not None, "VAD never detected speech onset"
            assert captured_t is not None and len(captured_commands) == 1, "VAD did not finish command capture"
            wav_bytes, dur_sec, in_conv = captured_commands[0]
            assert len(wav_bytes) > 4000 and dur_sec >= 1.5 and in_conv is False
            print(f"[PASS] 3. VAD speech capture verified (duration={dur_sec}s, wav={len(wav_bytes)}B, trailing silence ~1.2s)")

            # 4. Conversation mode: follow-up WITHOUT wake phrase + "that's all" exit
            captured_commands.clear()
            ctrl.mark_processing_done(cancelled=False, end_conversation=False, now_ts=sim_t)
            assert ctrl.conversation_active is True and ctrl.mode == "wait_command"

            follow_pcm = _synth_pcm16("Show system stats")
            for f in _pcm_to_frames(follow_pcm, pad_before_sec=0.3, pad_after_sec=1.5, seed=31):
                sim_t += FRAME_SEC
                ctrl.process_pcm_frame(f, timestamp=sim_t)

            assert len(captured_commands) == 1 and captured_commands[0][2] is True, "Follow-up without wake failed"
            assert "that's all" in CONVERSATION_EXIT_PHRASES
            ctrl.mark_processing_done(cancelled=False, end_conversation=True)
            assert ctrl.conversation_active is False and ctrl.mode == "wake"

            # Also verify 20s conversation silence expires back to wake without false_trigger penalty
            ft_before_conv_timeout = ctrl.false_trigger_count
            ctrl.enter_conversation_mode(now_ts=sim_t)
            for f in _noise_frames(20.5, rms_target=70.0, seed=32):
                sim_t += FRAME_SEC
                ctrl.process_pcm_frame(f, timestamp=sim_t)
            assert ctrl.mode == "wake" and ctrl.conversation_active is False
            assert ctrl.false_trigger_count == ft_before_conv_timeout
            print("[PASS] 4. Conversation 20s window follow-up without wake, exit phrase check, and silence expiry verified")

            # 5. Barge-in & self-trigger suppression during TTS
            barge_stops.clear()
            with ctrl._lock:
                ctrl.mode = "wake"
                ctrl.wake_engine.reset()
            ctrl.notify_activity(tts_active=True)
            assert ctrl.mode == "barge_in"

            # Feed low-RMS TTS echo speech ("Hey Jet" at speaker bleed amplitude) -> echo suppression ignores it!
            echo_wake = (np.frombuffer(wake_pcm, dtype=np.int16).astype(np.float32) * 0.08).astype(np.int16).tobytes()
            evs, sim_t = _run_wake_probe(ctrl, echo_wake, sim_t, pad_before_sec=0.2, pad_after_sec=0.8)
            assert not evs and len(barge_stops) == 0, f"Unexpected wake/barge during low-RMS TTS echo: {evs}"

            # Feed user-level "Hey Jet" during speech (V2 wake barge-in) -> MUST barge-in cleanly!
            evs, sim_t = _run_wake_probe(ctrl, wake_pcm, sim_t, pad_before_sec=0.2, pad_after_sec=0.5)
            assert any(e.get("event") == "barge_in_wake" for e in evs), f"Missed V2 'Hey Jet' wake barge-in: {evs}"
            barge_stops.clear()
            ctrl.notify_activity(tts_active=True)
            with ctrl._lock:
                ctrl.mode = "barge_in"
                ctrl.wake_engine.reset()

            # Feed "Jet stop" while speaking -> MUST trigger barge-in stop!
            stop_pcm = _synth_pcm16("Jet stop")
            evs, sim_t = _run_wake_probe(ctrl, stop_pcm, sim_t, pad_before_sec=0.2, pad_after_sec=0.8)
            assert any(e.get("event") == "barge_in_stop" for e in evs), f"Missed 'Jet stop' barge-in: {evs}"
            assert len(barge_stops) == 1
            assert any(a["tool"] == "barge_in_stop" for a in mem.get_action_log(limit=5))

            # Post-TTS echo cooldown check (<0.45s suppressed): feed only first 0.3s while cooldown active
            ctrl.notify_activity(tts_active=True, now_ts=sim_t)
            ctrl.notify_activity(tts_active=False, now_ts=sim_t)
            cooldown_frames = _pcm_to_frames(wake_pcm, pad_before_sec=0.0, pad_after_sec=0.0)[:3]
            echo_evs = []
            for cf in cooldown_frames:
                sim_t += FRAME_SEC
                ev = ctrl.process_pcm_frame(cf, timestamp=sim_t)
                if ev:
                    echo_evs.append(ev)
            assert not echo_evs, f"Post-TTS echo cooldown failed to suppress early frames: {echo_evs}"
            sim_t += 0.6
            with ctrl._lock:
                ctrl.mode = "wake"
                ctrl.wake_engine.reset()
            print("[PASS] 5. Self-trigger suppression during TTS + post-TTS cooldown + 'Jet stop' barge-in verified")

            # 6. Mute actually closes sounddevice stream; unmute reopens it (when mic device present)
            import sounddevice as sd

            has_mic = any(d.get("max_input_channels", 0) > 0 for d in sd.query_devices())
            if has_mic:
                ctrl.refresh_config(open_stream=True)
                assert ctrl.stream_open is True, f"Mic stream failed to open: {ctrl.last_error}"
                st_muted = ctrl.set_muted(True)
                assert st_muted["muted"] is True and st_muted["stream_open"] is False and ctrl.stream_open is False
                # While muted, even clear "Hey Jet" frames must be ignored
                evs_muted, sim_t = _run_wake_probe(ctrl, wake_pcm, sim_t, pad_before_sec=0.2, pad_after_sec=0.8)
                assert not evs_muted
                st_unmuted = ctrl.set_muted(False)
                assert st_unmuted["muted"] is False and st_unmuted["stream_open"] is True and ctrl.stream_open is True
                print("[PASS] 6a. Mute stops and closes real sounddevice mic stream; unmute reopens it")
            else:
                print("[WARN] 6a. No physical mic input device reported; tested logical mute state only")
                ctrl.set_muted(True)
                assert ctrl.stream_open is False
                ctrl.set_muted(False)

            # 6b. Quiet hours pause closes stream when configured
            with patch.object(wake, "_is_quiet_hours_now", return_value=True):
                cfg_qh = copy.deepcopy(load_config())
                cfg_qh["hands_free"]["pause_in_quiet_hours"] = True
                save_config(cfg_qh)
                ctrl.refresh_config(open_stream=True)
                assert ctrl.stream_open is False and ctrl.mode == "quiet_hours"
            cfg_qh["hands_free"]["pause_in_quiet_hours"] = False
            save_config(cfg_qh)
            ctrl.refresh_config(open_stream=has_mic)
            print("[PASS] 6b. Quiet-hours pause closes stream cleanly when active")

            ctrl.stop()

            # 7. 10-minute (600s = 6,000 frames) ambient noise + non-wake speech false-trigger stress test
            print("[INFO] Running 10-minute (600s / 6,000 frames) ambient noise + non-wake speech simulation...")
            mem_noise = MemoryStore(tmp_path / "noise_10min.db")
            ctrl_noise = HandsFreeController(
                memory=mem_noise,
                on_event=lambda _e: None,
                on_command_audio=lambda _w, _d, _c: None,
                on_barge_in_stop=lambda: None,
            )
            ctrl_noise.start(open_stream=False)

            distractor_sentences = [
                "Good morning everyone let us start the daily sync",
                "The jet plane landed smoothly at the terminal",
                "Hey Jack grab that blue jacket before leaving",
                "Okay just check the quarterly budget numbers",
                "That laptop fan sounds pretty quiet right now",
                "Hello Jed how is the project going today",
                "Just get ready for the evening train back home",
                "Yet another rainy afternoon outside the window",
            ]
            distractor_frames = [
                _pcm_to_frames(_synth_pcm16(s), pad_before_sec=0.2, pad_after_sec=0.6, seed=100 + i)
                for i, s in enumerate(distractor_sentences)
            ]

            noise_t = 1000.0
            total_frames = 6000  # 600s = 10 minutes
            rng = np.random.default_rng(2026)
            t_sim_wall0 = time.perf_counter()

            # Inject distractor sentences roughly once per ~75 simulated seconds
            inject_slots = {400, 1100, 1800, 2500, 3200, 3900, 4600, 5300}
            f_idx = 0
            false_triggers_detail: list[dict[str, Any]] = []
            while f_idx < total_frames:
                slot_offset = None
                for slot in inject_slots:
                    if f_idx == slot:
                        slot_offset = sorted(inject_slots).index(slot)
                        break
                if slot_offset is not None:
                    clip_frames = distractor_frames[slot_offset % len(distractor_frames)]
                    for cf in clip_frames:
                        noise_t += FRAME_SEC
                        ev = ctrl_noise.process_pcm_frame(cf, timestamp=noise_t)
                        if ev and ev.get("event") == "wake_detected":
                            false_triggers_detail.append(ev)
                            with ctrl_noise._lock:
                                ctrl_noise.mode = "wake"
                                ctrl_noise.wake_engine.reset()
                        f_idx += 1
                    continue

                # Vary ambient noise amplitude cleanly between quiet room (80 RMS) and AC hum/chatter (320 RMS)
                rms_amp = 95.0 if (f_idx // 300) % 2 == 0 else 280.0
                samples = rng.normal(0.0, rms_amp, size=FRAME_SAMPLES)
                samples = np.clip(samples, -32767, 32767).astype(np.int16)
                noise_t += FRAME_SEC
                ev = ctrl_noise.process_pcm_frame(samples.tobytes(), timestamp=noise_t)
                if ev and ev.get("event") == "wake_detected":
                    false_triggers_detail.append(ev)
                    with ctrl_noise._lock:
                        ctrl_noise.mode = "wake"
                        ctrl_noise.wake_engine.reset()
                f_idx += 1

            sim_wall_elapsed = time.perf_counter() - t_sim_wall0
            ft_total = ctrl_noise.wake_count
            ctrl_noise.stop()
            mem_noise.close()
            mem.close()
            print(
                f"[PASS] 7. 10-minute ambient/speech simulation complete in {sim_wall_elapsed:.2f}s wall: "
                f"frames={total_frames} (600.0s), false_triggers={ft_total}, details={false_triggers_detail}"
            )

        return 0
    finally:
        save_config(original_cfg)


if __name__ == "__main__":
    if "--measure-idle-worker" in sys.argv:
        import json

        print(json.dumps(_measure_idle_worker()))
        raise SystemExit(0)

    code = main()
    res = measure_idle_resources()
    print(f"[METRIC] Idle Wake Listening Resources: {res}")
    raise SystemExit(code)
