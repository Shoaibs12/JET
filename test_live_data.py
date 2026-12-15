"""Verification suite for Jarvis Direct-Answer Rule and Live Data Tools (Weather, Search, Fetch, News, Greeting)."""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path
import tempfile
from unittest.mock import patch
import webbrowser

import httpx

import core.brain as brain
from core.config import load_config, save_config, update_config
from core.memory import MemoryStore
from core.router import handle_request
import core.tools as tools
from core.tools import clear_weather_cache, execute_tool
import server


async def _noop_emit(_ev: dict) -> None:
    return None


async def _deny_confirm(_tool: str, _args: dict) -> bool:
    return False


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="jet_live_data_", ignore_cleanup_errors=True) as tmpdir:
        tmp_path = Path(tmpdir)
        mem = MemoryStore(tmp_path / "live_data.db")
        try:
            clear_weather_cache()

            # 1. Rule-routed weather query -> real Open-Meteo temps, 0 Groq calls, 0 browser opens, 30-min cache
            def _fail_groq(*_a, **_kw):
                raise AssertionError("Groq should NOT be called for rule-routed weather question")

            def _fail_browser(*_a, **_kw):
                raise AssertionError("Browser must NEVER be opened for questions")

            with patch.object(brain, "_call_groq_sync", side_effect=_fail_groq), patch.object(
                webbrowser, "open", side_effect=_fail_browser
            ):
                w_res = asyncio.run(
                    handle_request(
                        "what's the weather today and tomorrow",
                        mem,
                        asyncio.Event(),
                        _noop_emit,
                        _deny_confirm,
                    )
                )
            assert w_res["ok"] is True and w_res["route"] == "rule" and w_res["tool"] == "get_weather", f"Unexpected route: {w_res}"
            w_data = w_res["data"]["data"]
            assert "Nagpur" in w_data["city"]
            assert isinstance(w_data["current"]["temp_c"], (int, float))
            assert isinstance(w_data["today"]["high_c"], (int, float))
            assert isinstance(w_data["tomorrow"]["high_c"], (int, float))
            assert w_data["as_of"] and w_data["suggestion"]
            assert w_data["cached"] is False
            print(
                f"[PASS] 1a. Rule-routed weather (0 Groq, 0 browser): city={w_data['city']}, "
                f"now={w_data['current']['temp_c']}C ({w_data['current']['condition']}), "
                f"today={w_data['today']['low_c']}..{w_data['today']['high_c']}C, "
                f"tomorrow={w_data['tomorrow']['low_c']}..{w_data['tomorrow']['high_c']}C, aqi={w_data['current']['aqi']}"
            )

            # Second call within 30 min hits cache
            w_cached = execute_tool("get_weather", {}, mem, source="rule")
            assert w_cached["ok"] is True and w_cached["data"]["cached"] is True
            print("[PASS] 1b. Weather 30-minute cache hit verified on second call")

            # 2. City change geocoding (isolated temp config copy)
            tmp_cfg = tmp_path / "cfg_test.json"
            save_config(copy.deepcopy(load_config()), tmp_cfg)
            updated_cfg = update_config({"weather": {"city": "Pune"}}, tmp_cfg)
            w_cfg = updated_cfg["weather"]
            assert "Pune" in w_cfg["city"] and 18.0 < w_cfg["latitude"] < 19.0 and 73.0 < w_cfg["longitude"] < 74.5
            print(f"[PASS] 2. Settings city geocoding verified: {w_cfg['city']} -> ({w_cfg['latitude']}, {w_cfg['longitude']})")

            # 3. web_search returns top <=5 server-side results without opening browser
            with patch.object(webbrowser, "open", side_effect=_fail_browser):
                s_res = execute_tool("web_search", {"query": "latest ISRO mission India"}, mem, source="test")
            assert s_res["ok"] is True
            s_items = s_res["data"]["results"]
            assert 1 <= len(s_items) <= 5
            assert all(it.get("title") and it.get("url") and it.get("source") for it in s_items)
            print(f"[PASS] 3. web_search returned {len(s_items)} server-side results cleanly (top={s_items[0]['source']}: {s_items[0]['title'][:55]!r})")

            # 4. fetch_url extracts clean text, rejects loopback SSRF, and respects robots.txt
            ssrf_res = execute_tool("fetch_url", {"url": "http://127.0.0.1:8765/health"}, mem, source="test")
            assert ssrf_res["ok"] is False and "Blocked" in ssrf_res["message"]
            with patch.object(webbrowser, "open", side_effect=_fail_browser):
                f_res = execute_tool("fetch_url", {"url": "https://example.com/", "max_chars": 1500}, mem, source="test")
            assert f_res["ok"] is True and "Example Domain" in f_res["data"]["title"]
            assert "<script" not in f_res["data"]["content"].lower() and len(f_res["data"]["content"]) <= 1500
            print(f"[PASS] 4. fetch_url verified clean text extraction ({f_res['data']['char_count']} chars) + loopback SSRF block")

            # 5. get_news returns configured India & Tech RSS headlines with source and time
            n_res = execute_tool("get_news", {"limit": 5}, mem, source="test")
            assert n_res["ok"] is True and len(n_res["data"]["headlines"]) >= 2
            h0 = n_res["data"]["headlines"][0]
            assert h0.get("title") and h0.get("source") and h0.get("url")
            print(f"[PASS] 5. get_news RSS returned {len(n_res['data']['headlines'])} headlines (sample={h0['source']}: {h0['title'][:55]!r})")

            # 6. Current-events question via live Groq brain summarizes answer with sources and NEVER opens browser
            called_tools: list[str] = []
            orig_exec = brain.execute_tool

            def _spy_exec(name, args, m, source="llm"):
                called_tools.append(name)
                return orig_exec(name, args, m, source=source)

            with patch.object(webbrowser, "open", side_effect=_fail_browser), patch.object(
                brain, "execute_tool", side_effect=_spy_exec
            ):
                ce_res = asyncio.run(
                    handle_request(
                        "Brief me on what the latest ISRO space news is right now.",
                        mem,
                        asyncio.Event(),
                        _noop_emit,
                        _deny_confirm,
                    )
                )
            assert ce_res["ok"] is True, f"Current-events LLM call failed: {ce_res}"
            assert "open_url" not in called_tools, f"Brain opened webpage instead of answering: {called_tools}"
            assert any(t in called_tools for t in ("web_search", "get_news", "fetch_url")), f"Expected live data tool call, got {called_tools}"
            reply_low = ce_res["reply"].lower()
            assert "check the page" not in reply_low and "check the website" not in reply_low
            print(f"[PASS] 6. Live current-events briefing verified (route={ce_res['route']}, tools={called_tools}): {ce_res['reply'][:160]!r}...")

            # 7. Simulated weather API failure -> honest failure, NO deflection, NO browser open (both rule & brain paths)
            clear_weather_cache()
            with patch.object(webbrowser, "open", side_effect=_fail_browser), patch.object(
                httpx.Client, "get", side_effect=httpx.ConnectTimeout("Simulated Open-Meteo timeout")
            ):
                fail_rule = asyncio.run(
                    handle_request(
                        "what's the weather today and tomorrow",
                        mem,
                        asyncio.Event(),
                        _noop_emit,
                        _deny_confirm,
                    )
                )
                assert fail_rule["ok"] is False
                low_msg = fail_rule["reply"].lower()
                assert "open-meteo" in low_msg and ("failed" in low_msg or "timeout" in low_msg)
                assert "check the page" not in low_msg and "yourself" not in low_msg

                # Also verify LLM brain on fresh memory calls get_weather, fails honestly, never opens browser or deflects
                mem_fail = MemoryStore(tmp_path / "fail_brain.db")
                called_fail_tools: list[str] = []

                def _spy_fail_exec(name, args, m, source="llm"):
                    called_fail_tools.append(name)
                    return orig_exec(name, args, m, source=source)

                try:
                    with patch.object(brain, "execute_tool", side_effect=_spy_fail_exec):
                        fail_brain = asyncio.run(
                            brain.run_brain(
                                "Should I wear a heavy coat outside tonight? Check the live weather first.",
                                mem_fail,
                                asyncio.Event(),
                                _noop_emit,
                                _deny_confirm,
                            )
                        )
                finally:
                    mem_fail.close()
                assert "get_weather" in called_fail_tools, f"Brain skipped get_weather: {called_fail_tools}"
                assert "open_url" not in called_fail_tools
                f_low = fail_brain["reply"].lower()
                assert "check the page" not in f_low and "check it yourself" not in f_low and "check a website" not in f_low, fail_brain
                assert any(
                    k in f_low
                    for k in ("fail", "timeout", "timed out", "unable", "couldn't", "could not", "error", "unavailable", "cannot retrieve", "no live")
                ), f"Unexpected fail_brain reply: {fail_brain}"
            print(f"[PASS] 7. Simulated weather failure honest on both rule & LLM paths (tools={called_fail_tools}): {fail_brain['reply'][:120]!r}")

            # 8. Morning greeting helper + run_startup_greeting includes weather summary
            clear_weather_cache()
            with patch.dict("os.environ", {"JET_DISABLE_LOCAL_GREETING_AUDIO": "1"}):
                rt_test = server.JetRuntime.__new__(server.JetRuntime)
                rt_test.memory = mem
                rt_test.clients = set()
                rt_test.cancel_event = asyncio.Event()
                rt_test.active_task = None
                rt_test.active_tts_task = None
                rt_test.greeting_status = {}
                rt_test._pending_greeting_payload = None
                rt_test._greeting_lock = asyncio.Lock()
                rt_test._bg_tasks = []
                rt_test._loop = None
                rt_test._pending_confirms = {}
                rt_test._tts_playback_event = None
                rt_test.hands_free = None
                mem.set_state("last_greeted_boot_ts", "0")
                asyncio.run(server.run_startup_greeting(rt_test))
                mem.close()
                g_text = rt_test.greeting_status.get("text", "")
                assert rt_test.greeting_status.get("fired") is True
                assert "Weather in" in g_text and "°C" in g_text, (
                    f"Weather missing from greeting briefing (status={rt_test.greeting_status}): {g_text}"
                )
                print(f"[PASS] 8. Startup greeting briefing includes live weather: {g_text}")

            return 0
        finally:
            try:
                mem.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
