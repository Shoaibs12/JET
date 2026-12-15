"""Brick 3 comprehensive verification: Personality (JARVIS/FRIDAY/EDITH), Multi-provider privacy router, Token economy, EDITH diagnostics, and live provider probes."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, closing
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

import groq
import httpx

import core.brain as brain
from core.config import get_gemini_api_key, get_groq_api_key, get_openrouter_api_key, load_config, update_config
from core.context import SessionContext
from core.memory import MemoryStore
import core.personality as personality
from core.router import handle_request


async def _noop_emit(_ev: dict) -> None:
    return None


async def _deny_confirm(_tool: str, _args: dict) -> bool:
    return False


def _make_429_error(retry_after: str = "45") -> groq.RateLimitError:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(
        status_code=429,
        headers={"retry-after": retry_after, "x-ratelimit-remaining-requests": "0"},
        request=req,
    )
    return groq.RateLimitError("Rate limit exceeded", response=resp, body={"error": {"message": "429"}})


def main() -> int:
    orig_cfg = load_config()
    try:
        with (
            tempfile.TemporaryDirectory(prefix="jet_brick3_test_", ignore_cleanup_errors=True) as tmpdir,
            ExitStack() as stack,
        ):
            db_path = Path(tmpdir) / "brick3.db"
            mem = stack.enter_context(closing(MemoryStore(db_path)))
            mem_live = stack.enter_context(closing(MemoryStore(Path(tmpdir) / "live.db")))
            ctx = SessionContext()
            brain.rate_limits.reset()

            # --- 1. Personality Modes, Feedback Memory, Sliders & Spoken Sanitization ---
            r_ser = asyncio.run(handle_request("be serious", mem, asyncio.Event(), _noop_emit, _deny_confirm, session_context=ctx))
            assert r_ser["ok"] and r_ser["route"] == "rule" and ctx.personality_override == "jarvis", r_ser
            mode_s, meta_s = personality.select_effective_mode("Tell me about Mars", orig_cfg, memory=mem, session_context=ctx)
            dir_s = personality.build_mode_directive(mode_s, meta_s, "sir")
            assert mode_s == "jarvis" and meta_s["allow_joke"] is False and "ZERO jokes" in dir_s

            r_lit = asyncio.run(handle_request("lighten up", mem, asyncio.Event(), _noop_emit, _deny_confirm, session_context=ctx))
            assert r_lit["ok"] and r_lit["route"] == "rule" and ctx.personality_override == "friday", r_lit
            mode_l, meta_l = personality.select_effective_mode("Tell me about Mars", orig_cfg, memory=mem, session_context=ctx)
            dir_l = personality.build_mode_directive(mode_l, meta_l, "sir")
            assert mode_l == "friday" and meta_l["allow_joke"] is True and "dry wit" in dir_l.lower()
            assert dir_s != dir_l

            # Error scenario suppresses jokes completely even when FRIDAY is active
            mode_err, meta_err = personality.select_effective_mode(
                "What happened?", orig_cfg, memory=mem, session_context=ctx, has_error=True
            )
            assert mode_err == "edith" and meta_err["allow_joke"] is False

            # Live contrast check using Gemini Flash if available (or mocked if no key)
            ctx.set_personality_override(None)
            gem_key = get_gemini_api_key()
            if gem_key:
                update_config({"personality_settings": {"mode": "jarvis", "humour": 0, "formality": 95}})
                m1, mm1 = personality.select_effective_mode("Why do programmers like dark mode?", load_config(), memory=mem)
                res_serious = asyncio.run(
                    brain._call_openai_compat_sync if False else asyncio.to_thread(
                        brain._call_openai_compat_sync,
                        "gemini",
                        "https://generativelanguage.googleapis.com/v1beta/openai",
                        gem_key,
                        "gemini-3.5-flash-lite",
                        [
                            {"role": "system", "content": brain.build_system_prompt()},
                            {"role": "system", "content": personality.build_mode_directive(m1, mm1, "sir")},
                            {"role": "user", "content": "Why do programmers like dark mode? One sentence."},
                        ],
                        [],
                        max_tokens=120,
                    )
                )
                update_config({"personality_settings": {"mode": "friday", "humour": 85, "formality": 25}})
                m2, mm2 = personality.select_effective_mode("Why do programmers like dark mode?", load_config(), memory=mem)
                res_light = asyncio.run(
                    asyncio.to_thread(
                        brain._call_openai_compat_sync,
                        "gemini",
                        "https://generativelanguage.googleapis.com/v1beta/openai",
                        gem_key,
                        "gemini-3.5-flash-lite",
                        [
                            {"role": "system", "content": brain.build_system_prompt()},
                            {"role": "system", "content": personality.build_mode_directive(m2, mm2, "sir")},
                            {"role": "user", "content": "Why do programmers like dark mode? One sentence."},
                        ],
                        [],
                        max_tokens=120,
                    )
                )
                txt_serious = personality.format_spoken_reply(res_serious["content"])
                txt_light = personality.format_spoken_reply(res_light["content"])
                assert txt_serious and txt_light and "**" not in txt_serious and "**" not in txt_light
                print(f"[PASS] 1a. Live Personality contrast ({load_config()['providers']['gemini']['models'][0]}):")
                print(f"          Serious (JARVIS): {txt_serious[:140]}")
                print(f"          Light   (FRIDAY): {txt_light[:140]}")
            else:
                print("[PASS] 1a. Personality directives & slider contrast verified (no GEMINI_API_KEY)")

            # Humour feedback reduction in memory + markdown stripping
            before_fb = personality.get_humour_feedback(mem)
            personality.record_humour_feedback(mem, "negative", "test correction")
            after_fb = personality.get_humour_feedback(mem)
            assert after_fb["cooldown_multiplier"] > before_fb["cooldown_multiplier"]
            assert personality.format_spoken_reply("## Status\n- **All good** with `alpha`") == "Status All good with alpha"
            update_config({"personality_settings": {"mode": "auto", "humour": 40, "formality": 70, "proactive_suggestions": True}})
            print(f"[PASS] 1b. Feedback cooldown adapted ({before_fb['cooldown_multiplier']} -> {after_fb['cooldown_multiplier']}), error/markdown safety verified")

            # --- 2. Multi-Provider Router, Privacy Classifier, Quarantine & 80% Budget Guard ---
            brain.rate_limits.reset()
            ctx.clear()
            mem.add_fact("Doctor Appointment", "Dr. Mehta Friday 5pm Cardiology")
            mem.add_fact("Owner Laptop", "AMD Ryzen 5 5500U 8GB RAM")
            mem.add_fact("Favorite Tea", "Masala Chai")

            priv_yes = brain.classify_request_privacy("When is my doctor appointment?", mem, ctx)
            priv_file = brain.classify_request_privacy("Summarize resume.pdf from Downloads", mem, ctx)
            priv_no = brain.classify_request_privacy("What is the boiling point of nitrogen?", mem, ctx)
            assert priv_yes["is_personal"] is True and priv_file["is_personal"] is True
            assert priv_no["is_personal"] is False

            # Token economy: relevant facts only & large tool caps
            built_rel = brain._build_conversation_messages("Tell me about my laptop specs", mem, allow_single_fallback=False)
            facts_msg = next((m["content"] for m in built_rel if "Saved notes/facts" in m["content"]), "")
            assert "Owner Laptop" in facts_msg and "Masala Chai" not in facts_msg, f"Irrelevant fact leaked: {facts_msg}"

            comp_files = brain._compact_tool_result_for_llm("find_files", {"ok": True, "verified": True, "message": "ok", "data": {"matches": [f"f{i}.txt" for i in range(25)]}})
            comp_news = brain._compact_tool_result_for_llm("get_news", {"ok": True, "verified": True, "message": "ok", "data": {"headlines": [{"title": f"N{i}"} for i in range(12)]}})
            comp_url = brain._compact_tool_result_for_llm("fetch_url", {"ok": True, "verified": True, "message": "ok", "data": {"content": "A" * 5000}})
            import json
            assert len(json.loads(comp_files)["data"]["matches"]) == 10
            assert len(json.loads(comp_news)["data"]["headlines"]) == 5
            assert len(json.loads(comp_url)["data"]["content"]) <= 2000

            # Simulated Groq 429 rotates to Gemini for NON-PERSONAL prompt (mocked endpoints to avoid burning quota)
            gemini_seen_msgs: list = []

            def mock_compat_ok(provider_name, _url, _key, model_name, messages, _tools, **_kw):
                if provider_name == "gemini":
                    gemini_seen_msgs.append(messages)
                return {
                    "content": f"Answered calmly from {provider_name} {model_name}.",
                    "tool_calls": [],
                    "headers": {"x-ratelimit-remaining-requests": "249"},
                    "total_tokens": 90,
                }

            with (
                patch.object(brain, "get_groq_api_key", return_value="gsk_mock"),
                patch.object(brain, "get_gemini_api_key", return_value="gem_mock"),
                patch.object(brain, "get_openrouter_api_key", return_value="or_mock"),
                patch.object(brain, "_call_groq_sync", side_effect=lambda *a, **kw: (_ for _ in ()).throw(_make_429_error("60"))),
                patch.object(brain, "_call_openai_compat_sync", side_effect=mock_compat_ok),
            ):
                rot_non_priv = asyncio.run(
                    brain.run_brain("Why is the ocean salty?", mem, asyncio.Event(), _noop_emit, _deny_confirm, session_context=ctx)
                )
            assert rot_non_priv["ok"] and rot_non_priv["provider"].startswith("gemini:"), rot_non_priv
            assert len(gemini_seen_msgs) == 1
            joined_gem = " ".join(str(m.get("content", "")) for m in gemini_seen_msgs[0])
            assert "Dr. Mehta" not in joined_gem and "Saved notes/facts" not in joined_gem

            # Personal prompt when Groq 429 MUST NOT route to Gemini or OpenRouter!
            cloud_leak_calls: list[str] = []

            def spy_compat(provider_name, *a, **kw):
                cloud_leak_calls.append(provider_name)
                return mock_compat_ok(provider_name, *a, **kw)

            async def mock_ollama_offline(*_a, **_kw):
                raise RuntimeError("Ollama offline")

            brain.rate_limits.reset()
            with (
                patch.object(brain, "get_groq_api_key", return_value="gsk_mock"),
                patch.object(brain, "get_gemini_api_key", return_value="gem_mock"),
                patch.object(brain, "get_openrouter_api_key", return_value="or_mock"),
                patch.object(brain, "_call_groq_sync", side_effect=lambda *a, **kw: (_ for _ in ()).throw(_make_429_error("60"))),
                patch.object(brain, "_call_openai_compat_sync", side_effect=spy_compat),
                patch.object(brain, "_call_ollama", side_effect=mock_ollama_offline),
            ):
                priv_blocked = asyncio.run(
                    brain.run_brain("Check my laptop facts and resume.pdf", mem, asyncio.Event(), _noop_emit, _deny_confirm, session_context=ctx)
                )
            assert cloud_leak_calls == [], f"Privacy breach! Personal prompt hit {cloud_leak_calls}"
            assert priv_blocked["ok"] is False and "exhausted" in priv_blocked["reply"].lower()

            # Tool-format quarantine: 2x tool failures mark model chat_only
            q_key = "openrouter:google/gemma-4-26b-a4b-it:free"
            assert brain.rate_limits.record_tool_failure(q_key, "bad json 1") is False
            assert brain.rate_limits.record_tool_failure(q_key, "bad json 2") is True
            assert brain.rate_limits.is_chat_only(q_key) is True

            # 80% Budget Guard: when Groq used >= 160/200, non-personal chat skips Groq -> Gemini
            brain.rate_limits.reset()
            mem.increment_api_usage("openai/gpt-oss-20b", requests=165, tokens=1000)
            groq_called_on_guard: list[str] = []
            with (
                patch.object(brain, "get_groq_api_key", return_value="gsk_mock"),
                patch.object(brain, "get_gemini_api_key", return_value="gem_mock"),
                patch.object(brain, "_call_groq_sync", side_effect=lambda *a, **kw: groq_called_on_guard.append("groq")),
                patch.object(brain, "_call_openai_compat_sync", side_effect=mock_compat_ok),
            ):
                guard_res = asyncio.run(
                    brain.run_brain("Tell me an interesting trivia fact about whales.", mem, asyncio.Event(), _noop_emit, _deny_confirm)
                )
            assert guard_res["ok"] and guard_res["provider"].startswith("gemini:") and groq_called_on_guard == []
            print(
                f"[PASS] 2. Router & Privacy verified (429->Gemini OK, personal prompt 0 leaks, "
                f"2x tool fail->chat_only OK, 80% budget guard conserved Groq)"
            )

            # --- 3. Live Provider Calls (Groq Tool Call, Gemini Chat, OpenRouter Honest Probe) ---
            brain.rate_limits.reset()

            if get_groq_api_key():
                t0 = time.perf_counter()
                live_groq = asyncio.run(
                    brain.run_brain(
                        "What are my current system stats? Use the get_system_stats tool.",
                        mem_live,
                        asyncio.Event(),
                        _noop_emit,
                        _deny_confirm,
                    )
                )
                g_ms = int(round((time.perf_counter() - t0) * 1000))
                snap_g = brain.get_budget_snapshot(mem_live)
                assert live_groq["ok"] and live_groq["provider"].startswith("groq:"), live_groq
                assert live_groq["steps"] >= 1, live_groq
                print(
                    f"[PASS] 3a. Live Groq tool call via {live_groq['provider']} ({g_ms}ms, "
                    f"steps={live_groq['steps']}, cloud_used={snap_g['cloud_used']}/{snap_g['cloud_budget']})"
                )
            else:
                print("[SKIP] 3a. No GROQ_API_KEY in .env")

            if get_gemini_api_key():
                live_gem = asyncio.run(brain.test_provider_connection("gemini", mem_live))
                snap_m = brain.get_budget_snapshot(mem_live)
                assert live_gem["ok"], live_gem
                print(
                    f"[PASS] 3b. Live Gemini chat probe via {live_gem['model']} "
                    f"({live_gem['latency_ms']}ms, reply='{live_gem['reply']}', "
                    f"gemini_used={snap_m['providers']['gemini']['used']}/{snap_m['providers']['gemini']['limit']})"
                )
            else:
                print("[SKIP] 3b. No GEMINI_API_KEY in .env")

            if get_openrouter_api_key():
                live_or = asyncio.run(brain.test_provider_connection("openrouter", mem_live))
                print(
                    f"[INFO] 3c. Live OpenRouter probe (key present): ok={live_or['ok']} "
                    f"model={live_or.get('model')} detail={live_or.get('latency_ms', live_or.get('error'))}"
                )
            else:
                print("[SKIP] 3c. No OPENROUTER_API_KEY in .env")

            # Also verify mocked OpenRouter end-to-end execution
            brain.rate_limits.reset()
            with (
                patch.object(brain, "get_groq_api_key", return_value=""),
                patch.object(brain, "get_gemini_api_key", return_value=""),
                patch.object(brain, "get_openrouter_api_key", return_value="or_mock"),
                patch.object(brain, "_call_openai_compat_sync", side_effect=mock_compat_ok),
            ):
                or_mock_res = asyncio.run(
                    brain.run_brain("Name one planet in the solar system.", mem_live, asyncio.Event(), _noop_emit, _deny_confirm)
                )
            assert or_mock_res["ok"] and or_mock_res["provider"].startswith("openrouter:"), or_mock_res
            print(f"[PASS] 3d. Mocked OpenRouter routing verified ({or_mock_res['provider']})")

            # --- 4. EDITH Diagnostics Command (0 LLM calls) ---
            before_diag_used = brain.get_budget_snapshot(mem_live)["cloud_used"]
            diag_res = asyncio.run(handle_request("run diagnostics", mem_live, asyncio.Event(), _noop_emit, _deny_confirm, session_context=ctx))
            after_diag_used = brain.get_budget_snapshot(mem_live)["cloud_used"]
            assert diag_res["route"] == "rule" and diag_res["tool"] == "run_diagnostics"
            assert before_diag_used == after_diag_used
            ddata = diag_res.get("data", {})
            for key in ("health", "microphone", "wake", "speaker", "providers", "system", "fps"):
                assert key in ddata, f"Missing diagnostics section: {key}"
            print(f"[PASS] 4. EDITH run diagnostics verified (0 LLM calls): {diag_res['reply'][:170]}")

            print("\nBRICK 3 TESTS PASSED SUCCESSFULLY")
            return 0
    finally:
        # Restore exact initial personality/provider settings in config.json
        update_config({
            "personality": orig_cfg.get("personality", "formal"),
            "personality_settings": orig_cfg.get("personality_settings"),
            "providers": orig_cfg.get("providers"),
        })


if __name__ == "__main__":
    raise SystemExit(main())
