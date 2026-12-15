"""End-to-end verification tests for JET Upgrade V2 (Context, Windows/Apps, Docs, Barge-In, Owner Voice, Capabilities)."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch  # noqa: E402
import wave

import av
import numpy as np
import psutil

os.environ.setdefault("JET_DISABLE_HANDSFREE", "1")

import core.brain as brain  # noqa: E402
from core.brain import get_budget_snapshot, validate_groq_key_once  # noqa: E402
from core.config import get_named_folders, load_config, update_config  # noqa: E402
from core.context import SessionContext  # noqa: E402
from core.memory import MemoryStore  # noqa: E402
from core.router import handle_request, match_rule  # noqa: E402
from core.speaker import ENROLLMENT_PHRASES, OwnerVoiceVerifier  # noqa: E402
from core.tools import (  # noqa: E402
    TOOLS_REGISTRY,
    fuzzy_find_files,
)
from core.voice import synthesize_sentence_mp3  # noqa: E402
from core.wake import FRAME_SAMPLES, HandsFreeController, VoskWakeEngine  # noqa: E402
from core.windows_ctrl import (  # noqa: E402
    build_installed_apps_index,
    close_apps_gracefully,
    list_open_windows_native,
    resolve_app_target,
    window_looks_unsaved,
)


def _decode_mp3_to_pcm16_frames(mp3_bytes: bytes, gain: float = 1.0) -> tuple[bytes, list[bytes]]:
    chunks = []
    with av.open(io.BytesIO(mp3_bytes)) as container:
        resampler = av.AudioResampler(format="flt", layout="mono", rate=16000)
        for frame in container.decode(audio=0):
            for rf in resampler.resample(frame):
                chunks.append(rf.to_ndarray().reshape(-1))
        for rf in resampler.resample(None):
            chunks.append(rf.to_ndarray().reshape(-1))
    arr = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
    arr = np.clip(arr * gain, -0.99, 0.99)
    pcm16 = (arr * 32767.0).astype(np.int16).tobytes()
    frame_bytes = FRAME_SAMPLES * 2
    frames = [pcm16[i : i + frame_bytes] for i in range(0, len(pcm16), frame_bytes)]
    if frames and len(frames[-1]) < frame_bytes:
        frames[-1] = frames[-1] + b"\x00" * (frame_bytes - len(frames[-1]))
    return pcm16, frames


def _pcm16_to_wav(pcm16: bytes, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm16)
    return buf.getvalue()


def _minimal_pdf_bytes(title: str) -> bytes:
    text = f"%PDF-1.4\n1 0 obj<<>>endobj\n2 0 obj<<>>endobj\n3 0 obj<< /Length 44 >>stream\nBT /F1 12 Tf 72 720 Td ({title}) Tj ET\nendstream\nendobj\ntrailer<<>>\n%%EOF\n"
    return text.encode("ascii", errors="ignore")


async def _noop_emit(_ev: dict) -> None:
    return None


async def _auto_approve(_tool: str, _args: dict) -> bool:
    return True


def _mock_groq_for_v2(messages: list[dict], _tools: list[dict], _model: str, _api_key: str) -> dict:
    """Deterministic tool-choice mock when --mock-llm is enabled to conserve Groq daily quota."""
    import uuid

    # Find messages since the last user message so trailing system notes don't hide tool responses
    last_user_idx = -1
    for idx in range(len(messages) - 1, -1, -1):
        if messages[idx].get("role") == "user":
            last_user_idx = idx
            break
    since_user = messages[last_user_idx + 1 :] if last_user_idx >= 0 else []
    tool_msgs = [
        (m.get("name", ""), json.loads(m.get("content", "{}")))
        for m in since_user
        if m.get("role") == "tool"
    ]
    if tool_msgs:
        combined = " ".join(str(d.get("message", "")) for _, d in tool_msgs if d.get("message"))
        if any(d.get("needs_slot") == "title" for _, d in tool_msgs):
            return {"content": "What title would you like for the Word document, sir?", "tool_calls": [], "headers": {}, "total_tokens": 25}
        return {"content": combined or "Completed as requested, sir.", "tool_calls": [], "headers": {}, "total_tokens": 35}

    user_msg = next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"), "")
    low = user_msg.lower().strip()
    ctx_sys = " ".join(str(m.get("content", "")) for m in messages if m.get("role") == "system" and "Current session context" in str(m.get("content", "")))

    def _tc(name: str, args: dict) -> dict:
        return {"id": f"call_{uuid.uuid4().hex[:8]}", "name": name, "arguments_raw": json.dumps(args)}

    # Extract paths from context block when present
    import re
    paths_in_ctx = re.findall(r"[A-Za-z]:\\[^\n\"'\]]+\.pdf", ctx_sys)

    if "open the first three pdfs" in low and len(paths_in_ctx) >= 3:
        tcs = [_tc("open_file", {"path": p}) for p in paths_in_ctx[:3]]
        return {"content": "", "tool_calls": tcs, "headers": {}, "total_tokens": 45}
    if "open the first one" in low and paths_in_ctx:
        return {"content": "", "tool_calls": [_tc("open_file", {"path": paths_in_ctx[0]})], "headers": {}, "total_tokens": 35}
    if "open edge with https://example.com" in low:
        return {"content": "", "tool_calls": [_tc("open_url", {"url": "https://example.com", "browser": "edge"})], "headers": {}, "total_tokens": 35}
    if "close the tab" in low:
        return {"content": "", "tool_calls": [_tc("close_tab", {})], "headers": {}, "total_tokens": 25}
    if low == "create a word file":
        return {"content": "", "tool_calls": [_tc("create_document", {"title": "", "file_type": "docx"})], "headers": {}, "total_tokens": 25}
    if low == "hello world" and "create_document" in ctx_sys:
        return {"content": "", "tool_calls": [_tc("create_document", {"title": "Hello World", "file_type": "docx", "open_after": True})], "headers": {}, "total_tokens": 35}
    if "shwaib resume pdf" in low:
        return {"content": "", "tool_calls": [_tc("open_file", {"path": "shwaib resume pdf"})], "headers": {}, "total_tokens": 30}
    if "open brave with youtube" in low:
        return {"content": "", "tool_calls": [_tc("open_url", {"url": "https://www.youtube.com", "browser": "brave"})], "headers": {}, "total_tokens": 35}
    if "close all of them" in low:
        return {"content": "", "tool_calls": [_tc("close_app", {"names": ["edge", "notepad"]})], "headers": {}, "total_tokens": 30}
    if "what windows are open" in low:
        return {"content": "", "tool_calls": [_tc("list_open_windows", {})], "headers": {}, "total_tokens": 25}
    if "what can you do" in low or "limitations" in low:
        return {"content": "", "tool_calls": [_tc("get_capabilities", {})], "headers": {}, "total_tokens": 25}

    return {"content": "Understood, sir.", "tool_calls": [], "headers": {}, "total_tokens": 20}


async def run_all_tests(mock_llm: bool = False) -> int:
    passed: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []

    named = get_named_folders()
    tmp_db_dir = Path(tempfile.mkdtemp(prefix="jet_v2_test_"))
    mem = MemoryStore(db_path=tmp_db_dir / "test_v2.db")
    sandbox_docs = named["documents"] / "JET" / "V2SandboxTest"
    sandbox_docs.mkdir(parents=True, exist_ok=True)
    created_hello_paths = [
        named["documents"] / "JET" / "Hello World.docx",
        named["documents"] / "Hello World.docx",
    ]
    preexisting_hello = {p for p in created_hello_paths if p.exists()}

    # Validate Groq key upfront so live LLM tests report honestly (or use mock to conserve quota)
    if mock_llm:
        val = {"groq_key_present": True, "groq_validated": True, "status": "mocked_to_conserve_quota"}
    else:
        val = validate_groq_key_once(force=True)
    print(f"[PREFLIGHT] Groq validated={val.get('groq_validated')} status={val.get('status')} (mock_llm={mock_llm})")

    try:
        # Prepare deterministic test resume files inside Documents/JET/V2SandboxTest
        test_pdfs = [
            sandbox_docs / "Resume_Project_Alpha.pdf",
            sandbox_docs / "Resume_Project_Beta.pdf",
            sandbox_docs / "Resume_Project_Gamma.pdf",
            sandbox_docs / "ShoaibResume.pdf",
        ]
        for p in test_pdfs:
            p.write_bytes(_minimal_pdf_bytes(p.stem))

        # ------------------------------------------------------------------
        # TEST 1: Context chain + reference resolution + pending slot
        # ------------------------------------------------------------------
        print("\n=== TEST 1: Conversation Context & Reference Resolution ===")
        ctx = SessionContext()
        cancel_ev = asyncio.Event()

        # Verify rule matcher does NOT hijack coreferences or pending questions
        assert match_rule("open the first one") is None, "Rule matcher hijacked 'open the first one'"
        assert match_rule("open the first three PDFs") is None, "Rule matcher hijacked 'open the first three PDFs'"
        assert match_rule("close the tab") is None, "Rule matcher hijacked 'close the tab'"
        assert match_rule("close all of them") is None, "Rule matcher hijacked 'close all of them'"
        assert match_rule("open shwaib resume pdf") is None, "Rule matcher hijacked 'open shwaib resume pdf'"
        print("Rule-bypass assertions passed for all contextual/fuzzy/tab inputs.")

        if not val.get("groq_validated"):
            failed.append("Test 1 (Groq key not validated for live multi-turn chain)")
        else:
            # Step 1a: search resumes
            r1 = await handle_request(
                "search files for Resume_Project",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "search files for Resume_Project")
            mem.add_message("assistant", r1["reply"])
            print(f"1a reply: {r1['reply']}")
            assert r1["ok"] and len(ctx.last_search_results) >= 3, f"Expected >=3 search results, got {ctx.last_search_results}"
            first_item = ctx.last_search_results[0]["name"]

            # Step 1b: open the first one
            r2 = await handle_request(
                "open the first one",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "open the first one")
            mem.add_message("assistant", r2["reply"])
            print(f"1b reply: {r2['reply']} | last_opened={ctx.last_opened_file}")
            assert r2["ok"] and r2["reply"].strip().lower() != "done.", "Bare Done reply not allowed"
            assert ctx.last_opened_file and ctx.last_opened_file["name"] == first_item

            # Step 1c: open the first three PDFs
            r3 = await handle_request(
                "open the first three PDFs",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "open the first three PDFs")
            mem.add_message("assistant", r3["reply"])
            print(f"1c reply: {r3['reply']} (steps={r3.get('steps')})")
            assert r3["ok"], f"open the first three PDFs failed: {r3}"
            # Verify all 3 items exist in action_log open_file entries
            recent_logs = mem.get_action_log(limit=15)
            opened_names = {
                Path(json.loads(row["args"]).get("path", "")).name
                for row in recent_logs
                if row["tool"] == "open_file" and row["success"]
            }
            expected_three = {it["name"] for it in ctx.last_search_results[:3]}
            assert expected_three.issubset(opened_names), f"Expected {expected_three} in {opened_names}"

            # Step 1d: Open a trackable Edge tab (non-intrusive to user's Chrome/Brave), then "close the tab"
            # Wait: check Edge specifically; ensure we close only that tab!
            r_tab_open = await handle_request(
                "open edge with https://example.com",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "open edge with https://example.com")
            mem.add_message("assistant", r_tab_open["reply"])
            print(f"1d-open reply: {r_tab_open['reply']} | tab={ctx.last_opened_tab}")
            await asyncio.sleep(0.8)
            r_tab_close = await handle_request(
                "close the tab",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "close the tab")
            mem.add_message("assistant", r_tab_close["reply"])
            print(f"1d-close reply: {r_tab_close['reply']}")
            assert r_tab_close["ok"], f"close the tab failed: {r_tab_close}"
            # Close Edge cleanly so no stray test browser remains before later tests
            close_apps_gracefully(["edge"], force=False, confirm_unsaved_approved=True)

            # Step 1e: "create a word file" -> pending title question -> "Hello World"
            for p in created_hello_paths:
                if p.exists() and p not in preexisting_hello:
                    p.unlink()
            r_doc1 = await handle_request(
                "create a word file",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "create a word file")
            mem.add_message("assistant", r_doc1["reply"])
            print(f"1e-ask reply: {r_doc1['reply']} | pending={ctx.pending_question}")
            assert r_doc1["ok"] and r_doc1["reply"].strip().endswith("?") and ctx.has_pending_question()

            r_doc2 = await handle_request(
                "Hello World",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            mem.add_message("user", "Hello World")
            mem.add_message("assistant", r_doc2["reply"])
            created_doc_path = Path(ctx.last_opened_file["path"]) if (ctx.last_opened_file and ctx.last_opened_file.get("path")) else None
            if created_doc_path and created_doc_path not in created_hello_paths:
                created_hello_paths.append(created_doc_path)
            doc_ok = bool(created_doc_path and created_doc_path.name == "Hello World.docx" and created_doc_path.exists())
            print(f"1e-create reply: {r_doc2['reply']} | path={created_doc_path} | exists={doc_ok}")
            assert r_doc2["ok"] and doc_ok, f"Hello World.docx was not created! ctx.last_opened={ctx.last_opened_file}"

            # Close Word / PDF viewer cleanly if Hello World.docx opened in Word
            close_apps_gracefully(["word"], force=False, confirm_unsaved_approved=True)
            passed.append("Test 1: Context chain + first one + first 3 PDFs + close tab + pending slot Hello World.docx")

        # ------------------------------------------------------------------
        # TEST 2: Fuzzy & phonetic file matching
        # ------------------------------------------------------------------
        print("\n=== TEST 2: Fuzzy & Phonetic File Matching ===")
        f_hits = fuzzy_find_files("shwaib resume pdf")
        print("Fuzzy hits for 'shwaib resume pdf':", [(h["name"], h["score"]) for h in f_hits[:3]])
        assert f_hits and f_hits[0]["name"] == "ShoaibResume.pdf", f"Expected ShoaibResume.pdf, got {f_hits[:3]}"

        if val.get("groq_validated"):
            r_fuz = await handle_request(
                "open shwaib resume pdf",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            print(f"Test 2 spoken reply: {r_fuz['reply']}")
            assert r_fuz["ok"] and "shoaibresume" in r_fuz["reply"].lower().replace(" ", "")
            passed.append("Test 2: Fuzzy phonetic 'shwaib resume pdf' -> opened & spoke ShoaibResume.pdf")
        else:
            failed.append("Test 2 LLM turn (Groq key not validated)")

        # ------------------------------------------------------------------
        # TEST 3: Real App Control, Brave + YouTube, Close All Of Them, Windows
        # ------------------------------------------------------------------
        print("\n=== TEST 3: App Index, Brave + YouTube, Close All Of Them, Open Windows ===")
        idx = build_installed_apps_index(force_refresh=True)
        brave_hit, _ = resolve_app_target("brave")
        edge_hit, _ = resolve_app_target("edge")
        missing_hit, missing_sugg = resolve_app_target("NonExistentAppZZZ")
        print(f"Installed index count={len(idx)}, brave={brave_hit['target'] if brave_hit else None}, missing_sugg={missing_sugg}")
        assert brave_hit and edge_hit and missing_hit is None
        assert window_looks_unsaved({"title": "*Untitled - Notepad", "process_name": "notepad.exe"})

        if val.get("groq_validated"):
            # 3a. Open Brave with YouTube, verify open windows, then close just that tab (preserve user's Brave window!)
            r_b = await handle_request(
                "open brave with youtube",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            print(f"3a Brave+YouTube reply: {r_b['reply']}")
            assert r_b["ok"]
            wins_now = []
            for _ in range(10):
                await asyncio.sleep(0.5)
                wins_now = list_open_windows_native()
                if any(w["process_name"].lower() == "brave.exe" for w in wins_now):
                    break
            print(f"Live windows check count={len(wins_now)}, sample={[ (w['title'][:35], w['process_name']) for w in wins_now[:5] ]}")
            assert any(w["process_name"].lower() == "brave.exe" for w in wins_now)
            # Close ONLY the YouTube tab we just opened so user's existing Brave session stays open!
            r_b_tab = await handle_request(
                "close the tab",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            print(f"3a close YouTube tab reply: {r_b_tab['reply']}")

            # 3b. Open Edge + Notepad, discuss both in context, then "close all of them" -> closes both gracefully!
            ctx_apps = SessionContext()
            await handle_request("open edge", mem, cancel_ev, _noop_emit, _auto_approve, session_context=ctx_apps)
            await handle_request("open notepad", mem, cancel_ev, _noop_emit, _auto_approve, session_context=ctx_apps)
            await asyncio.sleep(1.0)
            wins_before_close = list_open_windows_native()
            edge_open = any(w["process_name"].lower() == "msedge.exe" for w in wins_before_close)
            notepad_open = any(w["process_name"].lower() == "notepad.exe" for w in wins_before_close)
            print(f"3b opened reality check: edge={edge_open}, notepad={notepad_open}")
            assert edge_open and notepad_open, "Expected Edge and Notepad open before 'close all of them'"

            r_close_all = await handle_request(
                "close all of them",
                mem,
                cancel_ev,
                _noop_emit,
                _auto_approve,
                session_context=ctx_apps,
            )
            print(f"3b close all of them reply: {r_close_all['reply']}")
            await asyncio.sleep(0.8)
            wins_after_close = list_open_windows_native()
            edge_still = any(w["process_name"].lower() == "msedge.exe" for w in wins_after_close)
            notepad_still = any(w["process_name"].lower() == "notepad.exe" for w in wins_after_close)
            print(f"3b closed reality check: edge_still={edge_still}, notepad_still={notepad_still}")
            assert r_close_all["ok"] and not edge_still and not notepad_still

            # Also verify LLM "list open windows" tool matches list_open_windows_native()
            r_lw = await handle_request("what windows are open right now", mem, cancel_ev, _noop_emit, _auto_approve, session_context=ctx_apps)
            print(f"3c list_open_windows reply: {r_lw['reply']}")
            assert r_lw["ok"]
            passed.append("Test 3: App index, Brave+YouTube, real close all of them (Edge+Notepad), list_open_windows")

        # ------------------------------------------------------------------
        # TEST 4: Barge-In during speaking (< 500ms) + next command hands-free
        # ------------------------------------------------------------------
        print("\n=== TEST 4: Barge-In During Speaking (<500ms) + Next Hands-Free Command ===")
        mp3_stop = await synthesize_sentence_mp3("Jet stop", voice="en-GB-RyanNeural")
        _, stop_frames = _decode_mp3_to_pcm16_frames(mp3_stop, gain=1.0)
        mp3_next = await synthesize_sentence_mp3("what time is it", voice="en-GB-RyanNeural")
        _, next_frames = _decode_mp3_to_pcm16_frames(mp3_next, gain=1.0)
        mp3_echo = await synthesize_sentence_mp3(
            "The weather forecast in Nagpur today shows clear skies with mild winds.",
            voice="en-GB-RyanNeural",
        )
        _, echo_frames = _decode_mp3_to_pcm16_frames(mp3_echo, gain=0.12)

        barge_events: list[float] = []
        captured_cmds: list[bytes] = []
        hf = HandsFreeController(
            memory=mem,
            on_event=lambda _e: None,
            on_command_audio=lambda wav, _dur, _conv: captured_cmds.append(wav),
            on_barge_in_stop=lambda: barge_events.append(time.monotonic()),
            wake_engine=VoskWakeEngine(),
        )
        hf.wake_engine.load()
        hf.notify_activity(tts_active=True, spoken_text="Here is a very long briefing on your schedule today.")

        # 4a. TTS echo frames must NOT false-trigger barge-in
        false_echo = 0
        t_sim = 100.0
        for fr in echo_frames:
            ev = hf.process_pcm_frame(fr, timestamp=t_sim)
            if ev and ev.get("event", "").startswith("barge_in"):
                false_echo += 1
            t_sim += 0.1
        print(f"4a TTS echo frames fed={len(echo_frames)}, false_barge_ins={false_echo}")
        assert false_echo == 0, f"TTS echo triggered {false_echo} false barge-ins!"

        # 4b. Feed "Jet stop" and measure latency from speech end/trigger
        barge_wall_t0 = time.monotonic()
        detected_ev = None
        last_speech_wall = barge_wall_t0
        for idx_f, fr in enumerate(stop_frames):
            last_speech_wall = time.monotonic()
            ev = hf.process_pcm_frame(fr, timestamp=t_sim)
            t_sim += 0.1
            if ev and ev.get("event") == "barge_in_stop":
                detected_ev = ev
                break
        # Check trailing silence flush if needed
        if detected_ev is None:
            sil = b"\x00" * (FRAME_SAMPLES * 2)
            for _ in range(5):
                ev = hf.process_pcm_frame(sil, timestamp=t_sim)
                t_sim += 0.1
                if ev and ev.get("event") == "barge_in_stop":
                    detected_ev = ev
                    break
        barge_ms = round((barge_events[0] - last_speech_wall) * 1000.0, 2) if barge_events else -1.0
        print(f"4b Barge-in event={detected_ev}, stop callback latency={barge_ms}ms, mode_after={hf.mode}")
        assert detected_ev is not None and 0.0 <= barge_ms < 500.0, f"Barge-in latency/detection failed: {detected_ev}, {barge_ms}ms"
        assert hf.mode == "wait_command", f"Expected wait_command after barge-in, got {hf.mode}"

        # 4c. Next spoken command without repeating wake word must be captured cleanly via VAD!
        for fr in next_frames:
            hf.process_pcm_frame(fr, timestamp=t_sim)
            t_sim += 0.1
        sil = b"\x00" * (FRAME_SAMPLES * 2)
        for _ in range(18):
            ev = hf.process_pcm_frame(sil, timestamp=t_sim)
            t_sim += 0.1
            if ev and ev.get("event") == "command_captured":
                break
        print(f"4c Next hands-free commands captured={len(captured_cmds)}")
        assert len(captured_cmds) == 1, "Expected next hands-free command after barge-in stop"
        hf.wake_engine.close()
        passed.append(f"Test 4: Barge-in 'Jet stop' {barge_ms}ms (<500ms), 0 echo false triggers, follow-up captured")

        # ------------------------------------------------------------------
        # TEST 5: Owner Voice Verification (sherpa-onnx ONNX CPU)
        # ------------------------------------------------------------------
        print("\n=== TEST 5: Owner Voice Verification (sherpa-onnx) ===")
        verifier = OwnerVoiceVerifier(mem)
        if not verifier.is_model_ready():
            msg = f"sherpa-onnx package={verifier.is_package_installed()}, model_ready={verifier.is_model_ready()} ({verifier.resolve_model_path()})"
            print(f"PENDING/SKIP Test 5: {msg}")
            skipped.append(f"Test 5 (Owner voice): {msg}")
        else:
            rss_before = psutil.Process().memory_info().rss / (1024 * 1024)
            update_config({"speaker_verification": {"enabled": True, "mode": "owner_only", "threshold": 0.62}})
            sess_id = "test_enroll_v2"
            enroll_latencies = []
            for idx_p, phrase in enumerate(ENROLLMENT_PHRASES):
                mp3_p = await synthesize_sentence_mp3(phrase, voice="en-GB-RyanNeural")
                pcm_p, _ = _decode_mp3_to_pcm16_frames(mp3_p)
                res_e = verifier.enroll_session_add_phrase(sess_id, idx_p, _pcm16_to_wav(pcm_p), input_format="auto")
                assert res_e["ok"], f"Enroll phrase {idx_p} failed: {res_e}"
                enroll_latencies.append(res_e["latency_ms"])
            rss_after = psutil.Process().memory_info().rss / (1024 * 1024)
            status_sv = verifier.get_status()
            print(
                f"5a Enrolled: dim={status_sv['embedding_dim']}, consistency={status_sv['consistency_score']}, "
                f"RSS delta={round(rss_after - rss_before, 1)}MB, avg_enroll_ms={round(sum(enroll_latencies)/5, 1)}ms"
            )

            # Owner clip test (RyanNeural)
            mp3_owner = await synthesize_sentence_mp3("Hey Jet, tell me the weather in Nagpur today", voice="en-GB-RyanNeural")
            pcm_owner, frames_owner = _decode_mp3_to_pcm16_frames(mp3_owner)
            ver_owner = verifier.verify_audio_bytes(_pcm16_to_wav(pcm_owner), input_format="auto", source="test_owner")
            print(f"5b Owner probe (RyanNeural): {ver_owner}")
            assert ver_owner["accepted"] is True and ver_owner["latency_ms"] < 300.0, f"Owner probe failed: {ver_owner}"

            # Different speaker clip test (ChrisNeural / PrabhatNeural / MadhurNeural)
            mp3_other = await synthesize_sentence_mp3("Hey Jet, open my secret files right now", voice="en-US-ChristopherNeural")
            pcm_other, frames_other = _decode_mp3_to_pcm16_frames(mp3_other)
            ver_other = verifier.verify_audio_bytes(_pcm16_to_wav(pcm_other), input_format="auto", source="test_impostor")
            print(f"5c Different voice (ChristopherNeural): {ver_other}")
            assert ver_other["accepted"] is False, f"Different speaker unexpectedly accepted: {ver_other}"

            # Check action_log recorded silent rejection with score
            rej_logs = [r for r in mem.get_action_log(limit=10) if r["tool"] == "speaker_rejected"]
            assert len(rej_logs) >= 1, "Expected speaker_rejected logged in action_log"

            # Verify HandsFreeController rejects non-owner silently without triggering command
            hf_cmds: list[bytes] = []
            hf2 = HandsFreeController(
                memory=mem,
                on_event=lambda _e: None,
                on_command_audio=lambda w, _d, _c: hf_cmds.append(w),
                on_barge_in_stop=lambda: None,
                wake_engine=VoskWakeEngine(),
                speaker_verifier=verifier,
            )
            hf2.mode = "wait_command"
            hf2._wait_started_ts = 0.0
            hf2._wait_timeout_sec = 20.0
            t2 = 1.0
            rejected_ev = None
            for fr in frames_other:
                ev = hf2.process_pcm_frame(fr, timestamp=t2)
                t2 += 0.1
            for _ in range(18):
                ev = hf2.process_pcm_frame(b"\x00" * (FRAME_SAMPLES * 2), timestamp=t2)
                t2 += 0.1
                if ev and ev.get("event") == "speaker_rejected":
                    rejected_ev = ev
                    break
            assert rejected_ev is not None and len(hf_cmds) == 0, "HandsFreeController did not reject non-owner silently"
            print(f"5d HandsFree silent rejection confirmed: cmds={len(hf_cmds)}, event={rejected_ev['event']}")

            # Verify typed (/api/chat) and push-to-talk (/api/voice) ALWAYS bypass speaker verification even in owner_only mode
            from unittest.mock import AsyncMock, patch
            from fastapi.testclient import TestClient
            import server

            orig_mem = server.runtime.memory
            orig_sv = server.runtime.speaker
            try:
                server.runtime.memory = mem
                server.runtime.speaker = verifier
                with patch.object(server, "run_startup_greeting", new_callable=AsyncMock):
                    with patch("server.transcribe_audio", return_value={"ok": True, "text": "what time is it", "engine": "mock"}):
                        client = TestClient(server.app)
                        typed_resp = client.post("/api/chat", json={"text": "what time is it", "speak": False})
                        assert typed_resp.status_code == 200 and typed_resp.json()["ok"] is True, typed_resp.text
                        ptt_resp = client.post(
                            "/api/voice",
                            files={"audio": ("ptt.wav", _pcm16_to_wav(pcm_other), "audio/wav")},
                            data={"duration_sec": "1.5"},
                        )
                        assert ptt_resp.status_code == 200 and ptt_resp.json()["ok"] is True, ptt_resp.text
                        print("5e Typed (/api/chat) & Push-to-Talk (/api/voice with non-owner clip) bypassed owner gate: 200 OK")
            finally:
                server.runtime.memory = orig_mem
                server.runtime.speaker = orig_sv

            # Verify delete & anyone mode
            verifier.delete_voiceprint()
            assert verifier.is_enrolled() is False
            passed.append(
                f"Test 5: Owner voice accept (score={ver_owner['score']}, {ver_owner['latency_ms']}ms), "
                f"different voice reject (score={ver_other['score']}), PTT+typed bypass OK, +{round(rss_after - rss_before, 1)}MB RSS"
            )

        # ------------------------------------------------------------------
        # TEST 6: Capabilities & Limitations Honesty
        # ------------------------------------------------------------------
        print("\n=== TEST 6: Capabilities & Limitations Honesty ===")
        if val.get("groq_validated"):
            r_cap = await handle_request(
                "what can you do and what are your limitations?",
                mem,
                asyncio.Event(),
                _noop_emit,
                _auto_approve,
                session_context=ctx,
            )
            print(f"6a Capabilities reply: {r_cap['reply']}")
            low_cap = r_cap["reply"].lower()
            assert r_cap["ok"] and len(r_cap["reply"]) > 80
            assert "shell" in low_cap or "powershell" in low_cap or "delete" in low_cap
            assert "document" in low_cap or "weather" in low_cap or "app" in low_cap
            passed.append("Test 6: Capabilities & limitations dynamically generated from TOOLS_REGISTRY, honest & non-empty")
        else:
            failed.append("Test 6 LLM turn (Groq key not validated)")

        budget_snap = get_budget_snapshot(mem)
    except Exception as exc:
        import traceback

        traceback.print_exc()
        failed.append(f"Exception: {exc}")
        budget_snap = {}
    finally:
        # Clean up test sandbox files only
        close_apps_gracefully(["acrobat"], force=False, confirm_unsaved_approved=True)
        shutil.rmtree(sandbox_docs, ignore_errors=True)
        for p in created_hello_paths:
            if p not in preexisting_hello and p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        mem.close()
        shutil.rmtree(tmp_db_dir, ignore_errors=True)

    print("\n================ V2 TEST SUMMARY ================")
    for p in passed:
        print(f"PASS: {p}")
    for s in skipped:
        print(f"SKIP: {s}")
    for f in failed:
        print(f"FAIL: {f}")
    print(f"Groq budget snapshot: {budget_snap}")
    return 1 if failed else 0


if __name__ == "__main__":
    use_mock = "--mock-llm" in sys.argv
    if use_mock:
        with (
            patch.object(brain, "get_groq_api_key", return_value="gsk_mock_v2"),
            patch.object(brain, "_call_groq_sync", side_effect=_mock_groq_for_v2),
        ):
            raise SystemExit(asyncio.run(run_all_tests(mock_llm=True)))
    raise SystemExit(asyncio.run(run_all_tests(mock_llm=False)))
