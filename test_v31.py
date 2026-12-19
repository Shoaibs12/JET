"""JET Fix V3.1 tests: humour, tab awareness/switching, natural barge-in.

Runs without API keys or Windows: window/key/speaker layers are mocked,
audio is synthetic PCM frames. Live-model / real-Brave / real-room checks
remain for the user's laptop.
"""
from __future__ import annotations

import array
import json
import math
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.context import SessionContext
from core.memory import MemoryStore
from core.personality import (
    build_mode_directive,
    get_humour_feedback,
    is_casual_exchange,
    prime_humour,
    record_humour_feedback,
    resolve_personality_settings,
    select_effective_mode,
)
from core.router import match_rule
from core.tools import TOOLS_REGISTRY, bind_session_context, tool_switch_tab
from core.wake import HandsFreeController, NaturalBargeInDetector
from core.windows_ctrl import switch_tab_native

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def pcm_frame(rms_target: float, samples: int = 1600) -> bytes:
    amp = int(min(32000, rms_target * math.sqrt(2)))
    arr = array.array("h", [int(amp * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(samples)])
    return arr.tobytes()


CFG = {"personality_settings": {"mode": "auto", "humour": 55, "formality": 70,
                                "proactive_suggestions": True}}


def test_humour() -> None:
    print("\n== 1. FRIDAY humour ==")
    check("default humour 55", resolve_personality_settings({})["humour"] == 55)
    check("casual detection", is_casual_exchange("I'm tired today")
          and is_casual_exchange("what's the weather today")
          and not is_casual_exchange("open Brave and YouTube"))
    with tempfile.TemporaryDirectory() as td:
        mem = MemoryStore(Path(td) / "t.db")
        # 8-turn casual conversation: remark due at least twice, never in error turn
        due = 0
        for i in range(8):
            mode, meta = select_effective_mode("I'm a bit tired today, how are you?", CFG, memory=mem)
            print(f"  turn {i+1}: mode={mode} allow_joke={meta['allow_joke']} "
                  f"since={meta['exchanges_since_joke']} gap={meta['required_joke_gap']} "
                  f"cooldown={meta['cooldown_multiplier']}")
            check(f"turn{i+1} friday casual", mode == "friday")
            if meta["allow_joke"]:
                due += 1
                record_humour_feedback(mem, "joke_told")
            else:
                record_humour_feedback(mem, "normal_turn")
        check(">=2 light remarks due in 8 casual turns", due >= 2, f"due={due}")
        mode, meta = select_effective_mode("there was an error, the app crashed", CFG, memory=mem)
        check("error turn zero humour", not meta["allow_joke"] and mode in ("edith", "jarvis"))
        mode, meta = select_effective_mode("confirm before you lock pc", CFG, memory=mem,
                                           needs_confirmation=True)
        check("confirmation zero humour", not meta["allow_joke"])
        # lighten up primes next reply; be serious override blocks
        ctx = SessionContext(); ctx.set_personality_override("friday"); prime_humour(mem)
        mode, meta = select_effective_mode("how is your day", CFG, memory=mem, session_context=ctx)
        check("lighten up -> next reply may joke", mode == "friday" and meta["allow_joke"])
        ctx.set_personality_override("jarvis")
        mode, meta = select_effective_mode("how is your day", CFG, memory=mem, session_context=ctx)
        check("be serious -> jarvis, no joke", mode == "jarvis" and not meta["allow_joke"])
        # cooldown caps + decay: one ignored joke must not silence FRIDAY
        record_humour_feedback(mem, "ignored")
        st = record_humour_feedback(mem, "ignored")
        check("ignored cooldown capped <=1.6", st["cooldown_multiplier"] <= 1.6,
              f"mult={st['cooldown_multiplier']}")
        st = record_humour_feedback(mem, "negative")
        check("negative cooldown capped <=2.0", st["cooldown_multiplier"] <= 2.0,
              f"mult={st['cooldown_multiplier']}")
        # simulate 24h passing -> decay toward 1
        raw = json.loads(mem.get_state("humour_feedback"))
        raw["last_updated_ts"] = time.time() - 24 * 3600
        mem.set_state("humour_feedback", json.dumps(raw))
        decayed = get_humour_feedback(mem)["cooldown_multiplier"]
        check("cooldown decays over time", decayed < st["cooldown_multiplier"], f"decayed={decayed}")
        directive = build_mode_directive("friday", {"humour": 55, "formality": 60, "allow_joke": True})
        check("directive makes remark due", "DUE" in directive and "exactly ONE" in directive)


def test_tabs() -> None:
    print("\n== 2. Tab awareness + switch_tab ==")
    check("switch_tab whitelisted (>=30 tools; Brick 7 added screen tools)", "switch_tab" in TOOLS_REGISTRY and len(TOOLS_REGISTRY) >= 30)
    ctx = SessionContext()
    for url, title in (("https://youtube.com", "YouTube - Brave"),
                       ("https://en.wikipedia.org", "Wikipedia - Brave")):
        ctx.record_tool_execution("open_url", {"url": url, "browser": "brave"},
                                  {"ok": True, "data": {"url": url, "browser": "Brave",
                                   "window": {"hwnd": 42, "title": title, "process_name": "brave.exe"}}})
    check("both tabs tracked", [t["title"] for t in ctx.opened_tabs] == ["YouTube", "Wikipedia"],
          str(ctx.opened_tabs))
    check("resolve YouTube tab", ctx.resolve_tab_reference("the YouTube tab")["title"] == "YouTube")
    check("resolve other tab", ctx.resolve_tab_reference("the other tab")["title"] == "YouTube")
    check("resolve first tab", ctx.resolve_tab_reference("first tab")["title"] == "YouTube")
    check("prompt lists all tabs", "YouTube" in ctx.to_prompt_block() and "Wikipedia" in ctx.to_prompt_block())
    check("rule: move to YouTube tab", match_rule("move to the YouTube tab").name == "switch_tab")
    check("rule: close Wikipedia tab", match_rule("close the Wikipedia tab").args.get("target") == "Wikipedia")
    check("rule: close the tab", match_rule("close the tab").args == {})

    # Mocked window layer: Brave foreground on Wikipedia, Ctrl+Tab cycles to YouTube
    state = {"title": "Wikipedia - Brave"}
    titles = ["Wikipedia - Brave", "YouTube - Brave"]
    def fake_list():
        return [{"hwnd": 42, "title": state["title"], "process_name": "brave.exe",
                 "pid": 7, "is_foreground": True, "is_minimized": False}]
    def fake_keys(keys):
        assert keys == "ctrl+tab"
        state["title"] = titles[(titles.index(state["title"]) + 1) % len(titles)]
        return True
    res = switch_tab_native(match="YouTube", browser="Brave", known_tabs=ctx.opened_tabs,
                            target_tab=ctx.resolve_tab_reference("YouTube"),
                            send_keys_fn=fake_keys, list_windows_fn=fake_list,
                            focus_fn=lambda h: {"ok": True}, sleep_fn=lambda s: None)
    print("  switch result:", res["message"], "| method:", res.get("method"))
    check("switch to YouTube verified", res["ok"] and res["verified"] and "YouTube" in res["data"]["title_after"])
    ctx.record_tool_execution("switch_tab", {"match": "YouTube"}, res)
    check("active tab updated", ctx.active_tab_url == "https://youtube.com")
    # switch back via tool layer with mocked native deps is Windows-bound; test
    # unknown-tab honesty instead (never claims tracked tabs don't exist)
    bind_session_context(ctx)
    res2 = tool_switch_tab({"match": "Netflix"}, memory=None)  # type: ignore[arg-type]
    check("unknown tab lists known tabs", not res2["ok"] and "YouTube" in res2["message"])
    # close removes from tracking
    ctx.record_tool_execution("close_tab", {"target": "Wikipedia"},
                              {"ok": True, "data": {"closed_tab": {"url": "https://en.wikipedia.org", "title": "Wikipedia"}}})
    check("close removes tab", [t["title"] for t in ctx.opened_tabs] == ["YouTube"])
    ctx.record_tool_execution("close_app", {"name": "Brave"},
                              {"ok": True, "data": {"targets": ["brave"]}})
    check("close browser clears tabs", ctx.opened_tabs == [])


class _FakeEngine:
    name = "fake"
    def load(self): pass
    def update_phrases(self, phrases, barge_in_only=False): pass
    def process_frame(self, pcm, rms=0.0, timestamp=None): return None
    def reset(self): pass
    def close(self): pass


def test_barge_in() -> None:
    print("\n== 3. Natural barge-in ==")
    d = NaturalBargeInDetector(sensitivity=0.55)
    echo = [d.feed(r, 400) for r in (400, 420, 380, 410, 390)]
    check("TTS echo never interrupts", all(x is None for x in echo))
    cough = [d.feed(r, 400) for r in (2200, 300, 300, 300)]
    check("cough (1 frame) never interrupts", all(x is None for x in cough))
    speech = [d.feed(r, 400) for r in (1500, 1600, 1700)]
    check("sustained speech interrupts at ~300ms",
          speech[-1] is not None and speech[-1]["onset_ms"] == 300, str(speech[-1]))

    with tempfile.TemporaryDirectory() as td:
        mem = MemoryStore(Path(td) / "t.db")
        events, stops, commands = [], [], []
        ctl = HandsFreeController(mem, events.append,
                                  lambda wav, dur, conv: commands.append((wav, dur, conv)),
                                  lambda: stops.append(True),
                                  wake_engine=_FakeEngine())
        ctl.notify_activity(tts_active=True, spoken_text="The weather in Nagpur is sunny and warm today.")
        ctl._tts_echo_rms = 400.0
        t = 1000.0
        # echo-only frames: no interrupt
        for _ in range(5):
            t += 0.1
            ctl.process_pcm_frame(pcm_frame(400), timestamp=t)
        check("controller: echo no interrupt", not stops and ctl.mode == "barge_in")
        # user talks over TTS: "okay now open YouTube in Brave"
        result = None
        for _ in range(3):
            t += 0.1
            result = ctl.process_pcm_frame(pcm_frame(1700), timestamp=t) or result
        print("  interrupt result:", result)
        check("controller: speech stops TTS", bool(stops) and result and result["event"] == "natural_barge_in")
        check("controller: recording with pre-roll", ctl.mode == "recording" and len(ctl._cmd_frames) >= 3,
              f"frames={len(ctl._cmd_frames)}")
        # finish utterance with silence -> command captured (first words in pre-roll)
        for _ in range(14):
            t += 0.1
            ctl.process_pcm_frame(pcm_frame(60), timestamp=t)
        check("controller: interrupting utterance captured as command", len(commands) == 1,
              f"commands={len(commands)}")
        # other voice rejected when enrolled
        class Rejector:
            def verify_audio_bytes(self, wav, input_format="wav", source=""):
                return {"accepted": False, "enrolled": True, "score": 0.2}
        ctl2 = HandsFreeController(mem, events.append, lambda *a: None,
                                   lambda: stops.append(True), wake_engine=_FakeEngine(),
                                   speaker_verifier=Rejector())
        ctl2.notify_activity(tts_active=True, spoken_text="Long narration here.")
        ctl2._tts_echo_rms = 400.0
        before = len(stops); t = 2000.0; res = None
        for _ in range(3):
            t += 0.1
            res = ctl2.process_pcm_frame(pcm_frame(1800), timestamp=t) or res
        check("other voice does not interrupt", len(stops) == before
              and res and res["event"] == "natural_barge_rejected", str(res))


if __name__ == "__main__":
    test_humour()
    test_tabs()
    test_barge_in()
    print(f"\n{'V31:0 PASS' if not FAILURES else 'V31:1 FAIL ' + str(FAILURES)}")
    sys.exit(1 if FAILURES else 0)
