"""JET Brick 5 tests: memory + behaviour learning.

Stdlib + mocks only, synthetic action logs in a temp SQLite DB. No API keys,
no Windows, no network. Live-laptop behaviour (real usage patterns, nightly
run while JET is up, spoken confirmations) remains for the user's retest.
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.brain import (  # noqa: E402
    _build_conversation_messages,
    _ordered_providers_for_request,
    classify_request_privacy,
)
from core.config import load_config  # noqa: E402
from core.learning_engine import LearningEngine  # noqa: E402
from core.memory import MemoryStore  # noqa: E402
from core.router import match_rule  # noqa: E402
from core.tools import TOOLS_REGISTRY, execute_tool  # noqa: E402

FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def fresh_engine(td: str, **cfg_over) -> tuple[MemoryStore, LearningEngine]:
    memory = MemoryStore(Path(td) / "jet.db")
    cfg = {"learning": {"nightly_hour": 2, "min_pattern_support": 3,
                        "sequence_min_support": 3, **cfg_over}}
    return memory, LearningEngine(memory, cfg)


def log_at(memory: MemoryStore, ts: datetime, tool: str, args: dict,
           success: bool = True) -> None:
    with memory.db_lock:
        memory.db_connection.execute(
            "INSERT INTO action_log (timestamp, tool, args, result, success, source) "
            "VALUES (?,?,?,?,?,'test')",
            (ts.isoformat(timespec="seconds"), tool, json.dumps(args),
             json.dumps({"ok": success}), 1 if success else 0),
        )
        memory.db_connection.commit()


def test_facts() -> None:
    print("\n== 1. Explicit facts CRUD ==")
    with tempfile.TemporaryDirectory() as td:
        memory, engine = fresh_engine(td)
        res = engine.remember_fact("my favourite colour is amber",
                                   title="Favourite colour", category="preference")
        check("remember ok + confidence/source",
              res["ok"] and res["fact"]["confidence"] == 0.95
              and res["fact"]["source"] == "explicit", str(res["fact"]))
        again = engine.remember_fact("my favourite colour is amber")
        check("re-stating dedupes + reinforces",
              not again["created"] and again["fact"]["confidence"] > 0.95
              and len(engine.list_facts()) == 1)
        engine.remember_fact("my sister lives in Pune", title="Sister")
        hits = engine.search_memory("what is my favourite colour")
        check("recall relevant first", bool(hits) and "amber" in hits[0]["content"]
              and hits[0]["personal"] is True, str(hits[:1]))
        check("recall irrelevant empty", engine.search_memory("quantum chromodynamics") == [])

        fixed = engine.correct_fact("favourite colour", "my favourite colour is teal")
        check("correct replaces + confidence 1.0",
              fixed["ok"] and fixed["corrected"]
              and fixed["fact"]["confidence"] == 1.0
              and not engine.search_memory("amber")
              and bool(engine.search_memory("teal")))

        # Legacy note import + forget erasure + tombstone (no resurrection).
        memory.add_fact(title="Old note", content="the wifi password hint is in the drawer",
                        tags="note")
        check("legacy import", engine.import_legacy_facts() == 1)
        check("legacy import idempotent", engine.import_legacy_facts() == 0)
        gone = engine.forget_fact("wifi password hint")
        check("forget legacy-imported fact", gone["ok"] and len(gone["forgotten"]) == 1)
        check("forgotten content erased + legacy row deleted",
              not engine.search_memory("wifi")
              and all("wifi" not in f["content"] for f in memory.list_facts()))
        check("tombstone blocks re-import",
              engine.import_legacy_facts() == 0 and not engine.search_memory("wifi"))
        check("forget unknown honest", not engine.forget_fact("nonexistent topic xyz")["ok"])
        memory.close()


def seed_behaviour(memory: MemoryStore) -> None:
    """4 mornings: open Brave 09:00 -> YouTube 09:02; humour + corrections."""
    for day in (10, 11, 12, 13):
        base = datetime(2026, 12, day, 9, 0)
        log_at(memory, base, "open_app", {"name": "Brave"})
        log_at(memory, base + timedelta(minutes=2), "open_url",
               {"url": "https://www.youtube.com/"})
    log_at(memory, datetime(2026, 12, 12, 10, 0), "humour_feedback",
           {"kind": "negative", "reason": "not funny"})
    log_at(memory, datetime(2026, 12, 12, 10, 5), "personality_mode",
           {"command": "be serious", "mode": "jarvis"})
    memory.set_state("humour_feedback", json.dumps(
        {"negative_count": 3, "positive_count": 1, "cooldown_multiplier": 1.6}))


def test_patterns_and_consolidation() -> None:
    print("\n== 2. Patterns + nightly consolidation ==")
    with tempfile.TemporaryDirectory() as td:
        memory, engine = fresh_engine(td)
        seed_behaviour(memory)
        now = datetime(2026, 12, 14, 9, 30)
        patterns = engine.observe_patterns(now=now)
        kinds = {p["kind"] for p in patterns}
        check("all pattern kinds mined",
              {"app_by_hour", "sequence", "correction", "humour"} <= kinds, str(kinds))
        app = next(p for p in patterns if p["kind"] == "app_by_hour")
        check("app-by-hour support/confidence",
              app["support_count"] == 4 and app["detail"]["hour"] == 9
              and 0.5 < app["confidence"] <= 0.95, str(app))
        seq = next(p for p in patterns if p["kind"] == "sequence")
        check("sequence steps replayable",
              seq["support_count"] >= 3
              and seq["detail"]["steps"][0]["tool"] == "open_app", str(seq["detail"]))
        humour = next(p for p in patterns if p["kind"] == "humour")
        check("humour recommendation", "reduce" in humour["detail"]["recommendation"])

        check("schedule: not due before nightly hour (never run)",
              not engine.should_run_consolidation(now=datetime(2026, 12, 14, 1, 0)))
        check("schedule: due after nightly hour",
              engine.should_run_consolidation(now=datetime(2026, 12, 14, 3, 0)))
        summary = engine.maybe_run_consolidation(now=datetime(2026, 12, 14, 3, 0))
        check("consolidation local + persists patterns",
              bool(summary) and summary["local_only"] and summary["patterns"] >= 4
              and len(engine.list_patterns()) >= 4, str(summary and summary["pattern_kinds"]))
        check("schedule: not due again same day",
              not engine.should_run_consolidation(now=datetime(2026, 12, 14, 23, 0))
              and engine.maybe_run_consolidation(now=datetime(2026, 12, 14, 23, 0)) is None)
        check("schedule: catch-up when >36h overdue",
              engine.should_run_consolidation(now=datetime(2026, 12, 16, 12, 0)))
        again = engine.consolidate(now=datetime(2026, 12, 14, 4, 0))
        app2 = next(p for p in engine.list_patterns("app_by_hour"))
        check("re-consolidation does not double-count",
              again["ok"] and app2["support_count"] == 4)
        memory.close()


def test_decay() -> None:
    print("\n== 3. Confidence decay ==")
    with tempfile.TemporaryDirectory() as td:
        memory, engine = fresh_engine(td)
        engine.remember_fact("explicit fact stays", confidence=0.95)
        engine.remember_fact("legacy style fact fades", confidence=0.8, source="legacy_note")
        with memory.db_lock:  # stale pattern that should be pruned
            memory.db_connection.execute(
                "INSERT INTO observed_patterns (pattern_key, kind, label, detail, "
                "support_count, confidence, status, first_seen_at, last_seen_at, updated_at) "
                "VALUES ('app_by_hour:old:3','app_by_hour','old','{}',3,0.2,'active',"
                "'2026-10-01T03:00:00','2026-10-01T03:00:00','2026-10-01T03:00:00')")
            memory.db_connection.commit()
        memory.set_state("learning_state", json.dumps(
            {"last_consolidation_at": "2026-10-15T03:00:00",
             "last_decay_at": "2026-10-15T03:00:00"}))
        engine.consolidate(now=datetime(2026, 12, 14, 3, 0))  # ~60 days, half-life 30
        facts = {f["content"]: f["confidence"] for f in engine.list_facts()}
        check("explicit fact floors, never silently forgotten",
              facts.get("explicit fact stays") == 0.6, str(facts))
        check("observed/legacy fact decays freely",
              abs(facts.get("legacy style fact fades", 1) - 0.2) < 0.01, str(facts))
        check("dead pattern pruned",
              all(p["pattern_key"] != "app_by_hour:old:3" for p in engine.list_patterns()))
        memory.close()


def test_offers_and_routines() -> None:
    print("\n== 4. Proactive offers + approval-gated routines ==")
    with tempfile.TemporaryDirectory() as td:
        memory, engine = fresh_engine(td)
        seed_behaviour(memory)
        engine.consolidate(now=datetime(2026, 12, 14, 3, 0))
        offers = engine.generate_proactive_offers(now=datetime(2026, 12, 14, 9, 5))
        kinds = {o["kind"] for o in offers}
        check("offers generated (app + routine)", {"open_app", "routine"} <= kinds,
              str([(o["kind"], o["message"][:40]) for o in offers]))
        check("no same-day nagging",
              engine.generate_proactive_offers(now=datetime(2026, 12, 14, 9, 20)) == [])

        routine_offer = next(o for o in offers if o["kind"] == "routine")
        routine_name = routine_offer["payload"]["routine"]
        proposed = engine.get_routine(routine_name)
        check("sequence routine only proposed, never auto-approved",
              proposed is not None and proposed["status"] == "proposed", str(proposed))
        calls: list[str] = []
        blocked = engine.run_routine(
            routine_name, lambda t, a: calls.append(t) or {"ok": True})
        check("unapproved routine never runs",
              not blocked["ok"] and blocked.get("needs_approval") and calls == [])
        accepted = engine.record_offer_feedback(routine_offer["offer_key"], True)
        check("accepting offer does NOT approve routine",
              accepted["ok"]
              and engine.get_routine(routine_name)["status"] == "proposed")

        app_offer = next(o for o in offers if o["kind"] == "open_app")
        engine.record_offer_feedback(app_offer["offer_key"], False)
        second = engine.record_offer_feedback(app_offer["offer_key"], False)
        check("repeated rejects suppress offer",
              second["offer"]["status"] == "suppressed"
              and second["offer"]["reject_count"] == 2)
        next_day = engine.generate_proactive_offers(now=datetime(2026, 12, 15, 9, 5))
        check("suppressed offer stays silent",
              all(o["offer_key"] != app_offer["offer_key"] for o in next_day))

        # Manual routine lifecycle with mock executor.
        bad = engine.propose_routine("danger", [{"tool": "lock_pc", "args": {}}])
        check("unsafe routine step rejected", not bad["ok"])
        ok = engine.propose_routine("morning", [
            {"tool": "open_app", "args": {"name": "Brave"}},
            {"tool": "get_weather", "args": {}},
        ])
        check("propose ok, still proposed",
              ok["ok"] and ok["routine"]["status"] == "proposed")
        check("approve works", engine.approve_routine("morning")["ok"])
        order: list[str] = []
        ran = engine.run_routine(
            "morning", lambda t, a: order.append(t) or {"ok": True, "message": t})
        check("approved routine runs steps in order",
              ran["ok"] and order == ["open_app", "get_weather"]
              and engine.get_routine("morning")["run_count"] == 1)
        check("re-proposing approved routine refused",
              not engine.propose_routine(
                  "morning", [{"tool": "get_time", "args": {}}])["ok"])
        memory.close()


def test_privacy_and_wiring() -> None:
    print("\n== 5. Privacy, prompt injection, tools/router wiring ==")
    with tempfile.TemporaryDirectory() as td:
        memory, engine = fresh_engine(td)
        engine.remember_fact("my favourite colour is amber", title="Favourite colour")

        block = engine.recall_for_prompt("what colour do I like")
        check("recall block relevant + marked personal + capped",
              "amber" in block and "Personal memory" in block
              and len(block) <= engine.cfg["max_recall_chars"], block[:90])
        check("recall block empty when irrelevant",
              engine.recall_for_prompt("explain photosynthesis in plants") == "")

        private = _build_conversation_messages(
            "what is my favourite colour", memory, include_facts=True)
        public = _build_conversation_messages(
            "what is my favourite colour", memory, include_facts=False,
            include_context=False, public_history_sanitized=True)
        check("memory in private set only",
              any("amber" in str(m["content"]) for m in private)
              and not any("amber" in str(m["content"]) for m in public))

        check("classify: memory request personal",
              classify_request_privacy("what do you remember about me", memory)["is_personal"])
        check("classify: learned-memory hit personal",
              classify_request_privacy("favourite colour", memory)["is_personal"])
        check("classify: general question not personal",
              not classify_request_privacy("explain photosynthesis", memory)["is_personal"])

        cfg = load_config()
        cfg["providers"]["privacy_filter"] = False
        cfg["providers"]["openrouter_privacy_filter"] = False
        providers = _ordered_providers_for_request(
            cfg, memory, is_personal=True, needs_tools=False)
        check("personal never to Gemini/OpenRouter even with toggles off",
              "gemini" not in providers and "openrouter" not in providers,
              str(providers))
        check("learning config present + sane",
              cfg["learning"]["enabled"] and cfg["learning"]["nightly_hour"] == 2)

        for name in ("remember_fact", "forget_fact", "correct_fact", "recall_memory",
                     "propose_routine", "approve_routine", "run_routine", "offer_feedback"):
            check(f"tool whitelisted: {name}", name in TOOLS_REGISTRY)
        check("confirm gates: forget + approve",
              TOOLS_REGISTRY["forget_fact"].confirm_required
              and TOOLS_REGISTRY["approve_routine"].confirm_required)
        res = execute_tool("remember_fact", {"content": "my city is Nagpur"}, memory, "test")
        check("execute_tool remember", res["ok"] and "Nagpur" in res["message"])
        res = execute_tool("recall_memory", {"query": "city"}, memory, "test")
        check("execute_tool recall", res["ok"] and "Nagpur" in res["message"])
        execute_tool("propose_routine",
                     {"name": "clock check", "steps": [{"tool": "get_time", "args": {}}]},
                     memory, "test")
        res = execute_tool("run_routine", {"name": "clock check"}, memory, "test")
        check("execute_tool run unapproved blocked",
              not res["ok"] and res.get("needs_approval"))
        execute_tool("approve_routine", {"name": "clock check"}, memory, "test")
        res = execute_tool("run_routine", {"name": "clock check"}, memory, "test")
        check("execute_tool run approved via tools interface", res["ok"], res["message"])
        res = execute_tool("forget_fact", {"query": "my city"}, memory, "test")
        check("execute_tool forget", res["ok"]
              and not engine.search_memory("Nagpur"))
        memory.close()

    rules = {
        "remember that my favourite colour is amber": "remember_fact",
        "forget about my favourite colour": "forget_fact",
        "what do you remember about my colour": "recall_memory",
        "what do you remember?": "recall_memory",
        "run my morning routine": "run_routine",
        "approve the morning routine": "approve_routine",
    }
    for text, expected in rules.items():
        rule = match_rule(text)
        check(f"router 0-LLM: {text!r}", rule is not None and rule.name == expected,
              str(rule))
    check("router: 'remember to...' not hijacked", match_rule("remember to buy milk") is None)
    check("router: forget/approve confirm-gated",
          match_rule("forget about my colour").confirm_required
          and match_rule("approve the morning routine").confirm_required)


def main() -> int:
    test_facts()
    test_patterns_and_consolidation()
    test_decay()
    test_offers_and_routines()
    test_privacy_and_wiring()
    print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    raise SystemExit(main())
