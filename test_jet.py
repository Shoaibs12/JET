"""End-to-end verification suite for JET Phase 1A."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import httpx
import psutil

from core.config import BASE_DIR, CONFIG_PATH, DB_PATH, load_config
from core.memory import MemoryStore
from core.router import match_rule
from core.tools import execute_tool

SERVER_URL = "http://127.0.0.1:8765"
PYTHON_EXE = str(BASE_DIR / ".venv" / "Scripts" / "python.exe")
REQUIRED_VOICES = {
    "en-GB-RyanNeural",
    "en-GB-ThomasNeural",
    "en-IN-PrabhatNeural",
    "en-US-ChristopherNeural",
    "en-AU-WilliamNeural",
    "hi-IN-MadhurNeural",
}


def wait_for_server(timeout_sec: float = 20.0) -> dict:
    deadline = time.time() + timeout_sec
    last_err = None
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{SERVER_URL}/health", timeout=2.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = exc
        time.sleep(0.35)
    raise RuntimeError(f"Server did not become healthy within {timeout_sec}s: {last_err}")


def start_server() -> subprocess.Popen:
    env = os.environ.copy()
    env["JET_DISABLE_LOCAL_GREETING_AUDIO"] = "1"
    return subprocess.Popen(
        [PYTHON_EXE, "server.py"],
        cwd=str(BASE_DIR),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


def stop_server(proc: subprocess.Popen) -> None:
    try:
        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        parent.terminate()
        gone, alive = psutil.wait_procs([parent, *children], timeout=6)
        for p in alive:
            try:
                p.kill()
            except psutil.NoSuchProcess:
                pass
    except psutil.NoSuchProcess:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def measure_tree_rss_mb(root_pid: int) -> float:
    proc = psutil.Process(root_pid)
    total = proc.memory_info().rss
    for child in proc.children(recursive=True):
        try:
            total += child.memory_info().rss
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    return round(total / (1024 * 1024), 1)


def main() -> int:
    backup_dir = Path(tempfile.mkdtemp(prefix="jet_test_bak_"))
    had_config = CONFIG_PATH.exists()
    had_db = DB_PATH.exists()
    if had_config:
        shutil.copy2(CONFIG_PATH, backup_dir / "config.json")
    if had_db:
        shutil.copy2(DB_PATH, backup_dir / "jet.db")

    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(str(DB_PATH) + suffix)
        if p.exists():
            p.unlink()

    proc1: subprocess.Popen | None = None
    proc2: subprocess.Popen | None = None
    screenshot_to_clean: Path | None = None
    failures: list[str] = []

    def check(name: str, fn) -> None:
        try:
            detail = fn()
            print(f"[PASS] {name}: {detail}")
        except Exception as exc:
            failures.append(f"{name}: {exc}")
            print(f"[FAIL] {name}: {exc}")

    try:
        # 1. Wake-phrase registry loads
        def test_wake_registry() -> str:
            cfg = load_config()
            phrases = {p["phrase"]: p for p in cfg.get("wake_phrases", [])}
            expected_enabled = ["Hey Jet", "Yo Jet", "Hi Jet", "Hello Jet", "Oho Jet", "Okay Jet", "Jet wake up"]
            for ph in expected_enabled:
                assert ph in phrases and phrases[ph]["enabled"] is True, f"Missing/disabled wake phrase: {ph}"
            assert "Jet" in phrases and phrases["Jet"]["enabled"] is False, "Bare 'Jet' must be disabled by default"
            return f"{len(phrases)} phrases loaded; bare 'Jet' enabled={phrases['Jet']['enabled']}"

        check("1. Wake-phrase registry", test_wake_registry)

        # 2. SQLite write/read
        def test_sqlite() -> str:
            mem = MemoryStore(backup_dir / "unit_test.db")
            msg = mem.add_message("user", "hello jet", source="test")
            fact = mem.add_fact("Test Title", "Test Body", tags="unit")
            rem = mem.add_reminder(5, "Drink water")
            log = mem.log_action("get_time", {}, {"ok": True}, success=True, source="test")
            mem.set_state("unit_key", "unit_val")
            assert mem.get_recent_messages(1)[0]["id"] == msg["id"]
            assert mem.list_facts(1)[0]["id"] == fact["id"]
            assert mem.get_pending_reminders()[0]["id"] == rem["id"]
            assert mem.get_action_log(1)[0]["id"] == log["id"]
            assert mem.get_state("unit_key") == "unit_val"
            mem.close()
            return "messages, facts, reminders, action_log, system_state verified"

        check("2. SQLite write/read", test_sqlite)

        # 3. Rule command routing without LLM
        def test_rule_matcher() -> str:
            assert match_rule("open notepad").name == "open_app"
            assert match_rule("close notepad").name == "close_app"
            assert match_rule("volume up").args["action"] == "up"
            assert match_rule("set volume to 42").args["level"] == 42
            assert match_rule("screenshot").name == "take_screenshot"
            lock_rule = match_rule("lock pc")
            assert lock_rule.name == "lock_pc" and lock_rule.confirm_required is True
            assert match_rule("what time is it").name == "get_time"
            assert match_rule("search files for notes").args["query"] == "notes"
            assert match_rule("open folder downloads").args["folder"] == "downloads"
            assert match_rule("remind me in 10 minutes to check oven").args["minutes"] == 10.0
            assert match_rule("note buy coffee beans").args["body"] == "buy coffee beans"
            assert match_rule("system stats").name == "get_system_stats"
            assert match_rule("stop").name == "stop"
            assert match_rule("Please check my current CPU and RAM usage using your tool.") is None
            return "all 12 rule patterns matched cleanly; open prompt returns None"

        check("3. Rule matcher (no LLM)", test_rule_matcher)

        # Start server #1
        proc1 = start_server()
        wait_for_server(25.0)
        time.sleep(1.5)

        # 4. /health + idle RAM
        def test_health() -> str:
            health = httpx.get(f"{SERVER_URL}/health", timeout=3.0).json()
            assert health["status"] == "ok", f"Unexpected /health: {health}"
            assert health["bind"] == "127.0.0.1:8765"
            assert health["providers"]["groq"]["groq_key_present"] is True, "GROQ_API_KEY not present"
            assert health["providers"]["groq"]["groq_validated"] is True, f"GROQ_API_KEY not validated: {health['providers']['groq']}"
            assert health["providers"]["groq"]["status"] == "ready", f"Unexpected Groq status: {health['providers']['groq']}"
            assert health["stt"]["local_model_loaded"] is False, "faster-whisper should remain unloaded at idle"
            assert health["cpu_threads_cap"] == 4
            server_rss_mb = health["stats"]["jet_ram_mb"]
            tree_rss_mb = measure_tree_rss_mb(proc1.pid)
            assert server_rss_mb < 600 and tree_rss_mb < 600, f"RAM exceeded 600 MB: {server_rss_mb}/{tree_rss_mb}"
            return (
                f"groq_key_present={health['providers']['groq']['groq_key_present']}, "
                f"groq_validated={health['providers']['groq']['groq_validated']}, "
                f"status={health['providers']['groq']['status']} | "
                f"Ollama={health['providers']['ollama']['status']} | "
                f"server_rss={server_rss_mb} MB (process_tree={tree_rss_mb} MB)"
            )

        check("4. /health & idle RAM", test_health)

        # 5. Live rule command routing without LLM
        def test_live_rule() -> str:
            r = httpx.post(f"{SERVER_URL}/api/chat", json={"text": "what time is it", "speak": False}, timeout=10.0)
            assert r.status_code == 200
            data = r.json()
            assert data["ok"] is True and data["route"] == "rule"
            return f"route={data['route']}, reply='{data['reply']}'"

        check("5. Live rule execution (no LLM)", test_live_rule)

        # 6. Startup greeting fires once on first start
        def test_greeting_first() -> str:
            g = httpx.get(f"{SERVER_URL}/api/greeting", timeout=3.0).json()
            assert g.get("fired") is True, f"Expected greeting to fire: {g}"
            return g.get("text", "")

        check("6. Startup greeting (first boot)", test_greeting_first)

        # 7. Voice picker + TTS produces audio in selected voice
        def test_voice_and_tts() -> str:
            cfg_resp = httpx.get(f"{SERVER_URL}/api/config", timeout=3.0).json()
            voice_ids = {v["id"] for v in cfg_resp["voice"]["available_voices"]}
            assert REQUIRED_VOICES.issubset(voice_ids), f"Missing voices: {REQUIRED_VOICES - voice_ids}"

            tts1 = httpx.post(
                f"{SERVER_URL}/api/tts/preview",
                json={"voice": "en-GB-RyanNeural", "text": "Testing Ryan voice."},
                timeout=20.0,
            )
            assert tts1.status_code == 200 and len(tts1.content) > 1000, f"Default TTS failed: {tts1.status_code}"

            upd = httpx.post(
                f"{SERVER_URL}/api/config",
                json={"voice": {"name": "en-IN-PrabhatNeural", "speed": "+10%", "pitch": "+2Hz"}},
                timeout=5.0,
            )
            assert upd.status_code == 200 and upd.json()["voice"]["name"] == "en-IN-PrabhatNeural"

            tts2 = httpx.post(
                f"{SERVER_URL}/api/tts/preview",
                json={"text": "Testing Prabhat voice."},
                timeout=20.0,
            )
            assert tts2.status_code == 200 and len(tts2.content) > 1000, f"Switched TTS failed: {tts2.status_code}"
            return (
                f"switched Ryan -> en-IN-PrabhatNeural; audio bytes: "
                f"Ryan={len(tts1.content)}, Prabhat={len(tts2.content)}"
            )

        check("7. Voice picker & TTS audio", test_voice_and_tts)

        # 8. Screenshot tool works
        def test_screenshot() -> str:
            nonlocal screenshot_to_clean
            shot_resp = httpx.post(
                f"{SERVER_URL}/api/chat",
                json={"text": "screenshot", "speak": False},
                timeout=10.0,
            )
            assert shot_resp.status_code == 200
            shot_data = shot_resp.json()
            assert shot_data["ok"] is True and shot_data["data"]["verified"] is True
            shot_path = Path(shot_data["data"]["data"]["path"])
            assert shot_path.exists() and shot_path.stat().st_size > 0
            screenshot_to_clean = shot_path
            return (
                f"{shot_data['data']['data']['width']}x{shot_data['data']['data']['height']} PNG, "
                f"{shot_path.stat().st_size} bytes at {shot_path}"
            )

        check("8. Screenshot tool", test_screenshot)

        # 9. Path safety boundary
        def test_path_boundary() -> str:
            mem_check = MemoryStore(backup_dir / "path_check.db")
            blocked = execute_tool(
                "read_text_file",
                {"path": r"C:\Windows\System32\drivers\etc\hosts"},
                mem_check,
                "test",
            )
            mem_check.close()
            assert blocked["ok"] is False
            return blocked["message"]

        check("9. Path safety restriction", test_path_boundary)

        # 10. One Groq tool call
        def test_groq_tool_call() -> str:
            groq_resp = httpx.post(
                f"{SERVER_URL}/api/chat",
                json={
                    "text": "Please check my current CPU and RAM usage using your system stats tool and give a one-sentence summary.",
                    "speak": False,
                },
                timeout=30.0,
            )
            assert groq_resp.status_code == 200, f"HTTP {groq_resp.status_code}"
            groq_data = groq_resp.json()
            assert groq_data["ok"] is True, groq_data.get("reply")
            assert groq_data["route"].startswith("groq:"), f"Expected Groq route, got {groq_data}"
            assert groq_data["steps"] >= 1, f"Expected >=1 tool step, got {groq_data}"
            hist = httpx.get(f"{SERVER_URL}/api/history", timeout=5.0).json()
            llm_logs = [a for a in hist["action_log"] if a["source"] == "llm" and a["tool"] == "get_system_stats"]
            assert llm_logs, "Expected get_system_stats in action_log with source='llm'"
            return f"route={groq_data['route']}, steps={groq_data['steps']}, reply='{groq_data['reply']}'"

        check("10. Groq tool call", test_groq_tool_call)

        # 11. Restart server within same Windows boot -> greeting must NOT fire again
        stop_server(proc1)
        proc1 = None
        proc2 = start_server()
        wait_for_server(25.0)
        time.sleep(1.0)

        def test_greeting_no_refire() -> str:
            g2 = httpx.get(f"{SERVER_URL}/api/greeting", timeout=3.0).json()
            assert g2.get("fired") is False and g2.get("reason") == "already_greeted_this_boot", f"Unexpected: {g2}"
            return f"fired={g2.get('fired')}, reason={g2.get('reason')}"

        check("11. No re-greeting on restart", test_greeting_no_refire)

        print(f"\nSUMMARY: {11 - len(failures)}/11 checks passed.")
        if failures:
            print("FAILURES:")
            for f in failures:
                print(f" - {f}")
            return 1
        return 0
    finally:
        if proc1 is not None:
            stop_server(proc1)
        if proc2 is not None:
            stop_server(proc2)
        if screenshot_to_clean and screenshot_to_clean.exists():
            try:
                screenshot_to_clean.unlink()
            except OSError:
                pass
        if had_config:
            shutil.copy2(backup_dir / "config.json", CONFIG_PATH)
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = Path(str(DB_PATH) + suffix)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
        if had_db:
            shutil.copy2(backup_dir / "jet.db", DB_PATH)
        shutil.rmtree(backup_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
