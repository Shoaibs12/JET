"""Tests for Groq rate-limit rotation, 429 cooldowns, api_usage budget, caching, and Whisper STT."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
import groq
import httpx

import core.brain as brain
from core.memory import MemoryStore, utc_today
from core.router import handle_request
import core.voice as voice
import server


async def _noop_emit(_ev: dict) -> None:
    return None


async def _deny_confirm(_tool: str, _args: dict) -> bool:
    return False


def _make_429_error(retry_after: str = "30") -> groq.RateLimitError:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    resp = httpx.Response(
        status_code=429,
        headers={
            "retry-after": retry_after,
            "x-ratelimit-remaining-requests": "0",
            "x-ratelimit-remaining-tokens": "0",
        },
        request=req,
    )
    return groq.RateLimitError("Rate limit exceeded", response=resp, body={"error": {"message": "429"}})


def _make_groq_ok(text: str, remaining_req: int = 99, remaining_tok: int = 95000, tokens: int = 140) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "headers": {
            "x-ratelimit-remaining-requests": str(remaining_req),
            "x-ratelimit-remaining-tokens": str(remaining_tok),
        },
        "total_tokens": tokens,
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jet_limits_test_") as tmpdir:
        db_path = Path(tmpdir) / "limits_test.db"
        mem = MemoryStore(db_path)
        brain.rate_limits.reset()

        # 1. Rotation list & forbidden model exclusion
        models = brain.get_groq_rotation_models()
        assert models == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"], f"Unexpected rotation: {models}"
        injected = brain.get_groq_rotation_models({"models": {"groq_models": ["openai/gpt-oss-20b", "qwen/qwen3.8-27b", "openai/gpt-oss-120b"]}})
        assert "qwen/qwen3.8-27b" not in injected
        print(f"[PASS] 1. Rotation order verified ({models}); qwen/qwen3.8-27b excluded")

        # 2. Static cacheable system prompt + history trim to 10 turns + facts
        p1 = brain.build_system_prompt()
        p2 = brain.build_system_prompt()
        assert p1 == p2, "System prompt must stay byte-identical for Groq prompt caching"
        mem.add_fact("User Laptop", "Ryzen 5 5500U, 8 GB RAM")
        for i in range(16):
            mem.add_message("user" if i % 2 == 0 else "assistant", f"Turn {i}", source="chat")
        built = brain._build_conversation_messages("Latest question", mem)
        # Expect: 1 static system prompt + 1 facts system msg + <=10 recent messages + 1 current user msg
        history_msgs = [m for m in built if m["role"] in ("user", "assistant")]
        assert built[0]["role"] == "system" and built[0]["content"] == p1
        assert any("Saved notes/facts" in m["content"] for m in built if m["role"] == "system")
        assert len(history_msgs) <= 11, f"History not trimmed to last 10 turns: {len(history_msgs)}"
        print(f"[PASS] 2. Static cache prefix verified; history trimmed to {len(history_msgs) - 1} recent turns + facts")

        # 3. Rule command ("what time is it") makes ZERO Groq calls
        before_usage = brain.get_budget_snapshot(mem)
        called_models: list[str] = []

        def fail_if_called(_messages, _tools, model_name, _api_key):
            called_models.append(model_name)
            raise AssertionError("Groq should never be called for rule command")

        with patch.object(brain, "_call_groq_sync", side_effect=fail_if_called):
            rule_res = asyncio.run(
                handle_request("what time is it", mem, asyncio.Event(), _noop_emit, _deny_confirm)
            )
        after_usage = brain.get_budget_snapshot(mem)
        assert rule_res["ok"] is True and rule_res["route"] == "rule"
        assert called_models == []
        assert after_usage["cloud_used"] == before_usage["cloud_used"] == 0
        print(f"[PASS] 3. Rule command ('what time is it') made 0 Groq calls (cloud_used={after_usage['cloud_used']})")

        # 4. Simulated 429 on gpt-oss-20b -> succeeds via gpt-oss-120b, logs cooldown, updates api_usage & /api/usage
        attempts_4: list[str] = []

        def mock_20b_429_120b_ok(_messages, _tools, model_name, _api_key):
            attempts_4.append(model_name)
            if model_name == "openai/gpt-oss-20b":
                raise _make_429_error(retry_after="45")
            return _make_groq_ok("Handled via 120b fallback, sir.", remaining_req=99, remaining_tok=95000, tokens=140)

        with (
            patch.object(brain, "get_groq_api_key", return_value="gsk_mock_key"),
            patch.object(brain, "_call_groq_sync", side_effect=mock_20b_429_120b_ok),
        ):
            rot_res = asyncio.run(
                handle_request("Summarize why sky is blue", mem, asyncio.Event(), _noop_emit, _deny_confirm)
            )

        assert rot_res["ok"] is True, f"Expected success on 120b: {rot_res}"
        assert rot_res["route"] == "groq:openai/gpt-oss-120b", f"Unexpected route: {rot_res}"
        assert attempts_4 == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]
        assert brain.rate_limits.is_cooling_down("openai/gpt-oss-20b") is True
        assert any(a["tool"] == "groq_rate_limit" for a in mem.get_action_log(10))

        # Check api_usage DB + server /api/usage match
        db_today = mem.get_api_usage_for_date()
        snap = brain.get_budget_snapshot(mem)
        assert db_today["openai/gpt-oss-20b"]["requests"] == 1
        assert db_today["openai/gpt-oss-120b"]["requests"] == 1
        assert db_today["openai/gpt-oss-120b"]["tokens"] == 140
        assert snap["cloud_used"] == 2 and snap["cloud_budget"] == 200
        assert snap["by_model"]["openai/gpt-oss-120b"]["remaining_requests"] == 99

        orig_mem = server.runtime.memory
        try:
            server.runtime.memory = mem
            with patch.object(server, "run_startup_greeting", new_callable=AsyncMock):
                client = TestClient(server.app)
                ui_usage = client.get("/api/usage").json()
                assert ui_usage["cloud_used"] == snap["cloud_used"] == 2
                assert ui_usage["cloud_budget"] == 200
                assert ui_usage["by_model"]["openai/gpt-oss-120b"]["remaining_requests"] == 99
        finally:
            server.runtime.memory = orig_mem

        print(
            f"[PASS] 4. Simulated 429 on gpt-oss-20b -> succeeded via {rot_res['route']}; "
            f"DB & /api/usage match ({ui_usage['cloud_used']}/{ui_usage['cloud_budget']}, "
            f"120b rem={ui_usage['by_model']['openai/gpt-oss-120b']['remaining_requests']})"
        )

        # 5. Both models mocked 429 -> graceful message, max 1 retry, rule command still works after
        brain.rate_limits.reset()
        attempts_5: list[str] = []

        def mock_both_429(_messages, _tools, model_name, _api_key):
            attempts_5.append(model_name)
            raise _make_429_error(retry_after="60")

        async def mock_ollama_down(*_args, **_kwargs):
            raise RuntimeError("Ollama offline")

        with (
            patch.object(brain, "get_groq_api_key", return_value="gsk_mock_key"),
            patch.object(brain, "get_gemini_api_key", return_value=""),
            patch.object(brain, "get_openrouter_api_key", return_value=""),
            patch.object(brain, "_call_groq_sync", side_effect=mock_both_429),
            patch.object(brain, "_call_ollama", side_effect=mock_ollama_down),
        ):
            exh_res = asyncio.run(
                handle_request("Write a haiku about rain", mem, asyncio.Event(), _noop_emit, _deny_confirm)
            )

        assert exh_res["ok"] is False
        assert exh_res["reply"] == "Sir, cloud allowance is exhausted for today, local commands still work", (
            f"Unexpected reply: {exh_res}"
        )
        assert attempts_5 == ["openai/gpt-oss-20b", "openai/gpt-oss-120b"], f"Must max 1 retry: {attempts_5}"

        usage_before_rule = brain.get_budget_snapshot(mem)["cloud_used"]
        rule_after = asyncio.run(
            handle_request("what time is it", mem, asyncio.Event(), _noop_emit, _deny_confirm)
        )
        usage_after_rule = brain.get_budget_snapshot(mem)["cloud_used"]
        assert rule_after["ok"] is True and rule_after["route"] == "rule"
        assert usage_after_rule == usage_before_rule
        print(
            f"[PASS] 5. Both models mocked 429 -> '{exh_res['reply']}'; "
            f"rule command after still worked (cloud_used unchanged at {usage_after_rule})"
        )

        # 6. 80% budget warning + UTC reset
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        mem.increment_api_usage("openai/gpt-oss-20b", requests=99, tokens=1000, date_utc=yesterday)
        # Add enough to today to hit >= 160/200 (80%)
        need = 160 - brain.get_budget_snapshot(mem)["cloud_used"]
        mem.increment_api_usage("openai/gpt-oss-20b", requests=need, tokens=5000)
        warnings1 = brain.check_budget_warnings(mem)
        warnings2 = brain.check_budget_warnings(mem)
        assert len(warnings1) == 1 and "80%+" in warnings1[0], f"Expected 80% warning: {warnings1}"
        assert warnings2 == [], "80% warning should fire once per UTC day"
        # Ensure yesterday's usage is isolated from today
        assert brain.get_budget_snapshot(mem)["cloud_used"] == 160
        print(f"[PASS] 6. 80% budget warning fired once for UTC day {utc_today()}; yesterday isolated")

        # 7. Whisper STT budget, Auto routing, 429 fallback, and clip preservation
        brain.rate_limits.reset()
        # Short clip in auto mode -> local faster-whisper (0 Whisper API calls)
        with patch.object(voice, "_run_local_stt", return_value="what time is it") as mock_local:
            stt_short = voice.transcribe_audio(b"fake_audio", "short.webm", memory=mem, duration_sec=2.0)
        assert stt_short["ok"] is True and stt_short["engine"] == "faster-whisper" and mock_local.called
        assert brain.get_budget_snapshot(mem)["whisper_used"] == 0

        # Long clip in auto mode -> Groq Whisper 429 -> falls back to local + logs rate limit + increments Whisper usage
        class _FakeGroqClient:
            def __init__(self, **_kw):
                self.audio = SimpleNamespace(
                    transcriptions=SimpleNamespace(
                        with_raw_response=SimpleNamespace(
                            create=lambda **_c_kw: (_ for _ in ()).throw(_make_429_error("30"))
                        )
                    )
                )

        with (
            patch.object(voice, "get_groq_api_key", return_value="gsk_mock_key"),
            patch.object(voice, "Groq", _FakeGroqClient),
            patch.object(voice, "_run_local_stt", return_value="long dictation fallback text"),
        ):
            stt_429 = voice.transcribe_audio(b"long_audio_bytes", "long.webm", memory=mem, duration_sec=8.5)
        assert stt_429["ok"] is True and stt_429["engine"] == "faster-whisper"
        assert brain.rate_limits.is_cooling_down("whisper-large-v3-turbo") is True
        assert any(a["tool"] == "whisper_rate_limit" for a in mem.get_action_log(5))
        assert brain.get_budget_snapshot(mem)["whisper_used"] == 1

        # Both Whisper & local fail -> audio clip preserved on disk (never lost)
        with (
            patch.object(voice, "get_groq_api_key", return_value=""),
            patch.object(voice, "_run_local_stt", side_effect=RuntimeError("no model")),
        ):
            stt_lost_check = voice.transcribe_audio(b"important_clip_data", "clip.webm", memory=mem, duration_sec=5.0)
        assert stt_lost_check["ok"] is False and stt_lost_check.get("saved_clip")
        saved_path = Path(stt_lost_check["saved_clip"])
        assert saved_path.exists() and saved_path.read_bytes() == b"important_clip_data"
        saved_path.unlink()
        print("[PASS] 7. Whisper STT Auto short->local, 429 fallback, api_usage count, and clip preservation verified")

        # 8. /health key validation separates groq_key_present from groq_validated
        brain.reset_groq_validation_cache()
        req401 = httpx.Request("GET", "https://api.groq.com/openai/v1/models")
        resp401 = httpx.Response(status_code=401, request=req401)
        err401 = groq.AuthenticationError("Invalid API Key", response=resp401, body={"error": {"message": "Invalid API Key"}})

        class _InvalidKeyGroq:
            def __init__(self, **_kw):
                self.models = SimpleNamespace(list=lambda: (_ for _ in ()).throw(err401))

        with (
            patch.object(brain, "get_groq_api_key", return_value="gsk_bad_key"),
            patch.object(brain, "Groq", _InvalidKeyGroq),
        ):
            val_bad = brain.validate_groq_key_once(force=True)
            health_bad = asyncio.run(brain.check_providers_health())
        assert val_bad["groq_key_present"] is True
        assert val_bad["groq_validated"] is False
        assert val_bad["status"] == "invalid_api_key"
        assert health_bad["groq"]["groq_validated"] is False
        assert health_bad["groq"]["status"] != "ready"
        brain.reset_groq_validation_cache()
        print(
            f"[PASS] 8. /health validation separates groq_key_present={health_bad['groq']['groq_key_present']} "
            f"from groq_validated={health_bad['groq']['groq_validated']} (status={health_bad['groq']['status']})"
        )

        mem.close()
        print("\nALL GROQ LIMIT & BUDGET TESTS PASSED (8/8)")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
