"""BRICK 6 tests: Supabase sync (mock HTTP, no network, no real keys) +
Android skeleton structure checks (no Android SDK -> XML + brace sanity).

Run: python test_brick6.py   (encryption tests skip honestly if the
optional `cryptography` package is not installed.)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import core.sync as sync
from core.sync import SyncClient, SyncError, get_sync_status, sanitize_payload

PASS = FAIL = SKIP = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


def settings(tmp: Path, device: str) -> dict:
    s = sync.load_sync_settings(config={})
    s["device_id"] = device
    s["queue_path"] = str(tmp / f"queue-{device}.json")
    return s


class FakeSupabase:
    """In-memory PostgREST stand-in: upsert on (collection, record_id), GET all."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str]] = []

    def transport(self, method, url, headers, body):
        self.calls.append((method, url))
        assert headers["apikey"] == "test-anon-key"
        assert headers["Authorization"] == "Bearer test-anon-key"
        if method == "POST":
            assert "on_conflict=collection,record_id" in url
            for row in body:
                key = (row["collection"], row["record_id"])
                old = self.rows.get(key)
                if old is None or row["updated_at"] >= old["updated_at"]:
                    self.rows[key] = row
            return 201, None
        if method == "GET":
            return 200, list(self.rows.values())
        return 405, {"error": "method"}


def make_client(tmp: Path, device: str, transport=None, passphrase="correct horse battery") -> SyncClient:
    return SyncClient(
        supabase_url="https://example.supabase.co",
        supabase_key="test-anon-key",
        passphrase=passphrase,
        settings=settings(tmp, device),
        transport=transport,
    )


def main() -> int:
    global SKIP
    tmp = Path(tempfile.mkdtemp(prefix="jet-brick6-"))
    print(f"encryption available: {sync.ENCRYPTION_AVAILABLE}")

    print("== disabled cleanly without env ==")
    with mock.patch.object(sync, "_read_env_file", return_value={}), \
            mock.patch.dict(os.environ, {}, clear=True):
        client = SyncClient.from_env(settings=settings(tmp, "laptop-test"))
    status = get_sync_status(client)
    check("status disabled", status["enabled"] is False)
    check("reason names missing vars",
          all(v in status["reason"] for v in ("SUPABASE_URL", "SUPABASE_KEY", "SYNC_PASSPHRASE")),
          status["reason"])
    check("status leaks no secrets", "test-anon-key" not in json.dumps(status))
    result = client.sync_once([])
    check("sync_once disabled, no raise", result["enabled"] is False)
    check("push disabled, nothing queued",
          client.push_records([{"x": 1}])["queued"] == 0)

    print("== denylist: never sync audio/voiceprint/files/keys ==")
    dirty = {
        "title": "Wi-Fi note", "content": "router in hall",
        "file_path": "C:/Users/Ted/secret.txt",
        "api_key": "gsk_shouldnotsync123456",
        "groq_api_key": "whatever", "session_token": "abc",
        "voiceprint": [0.1, 0.2], "speaker_embedding": [0.3],
        "audio": b"RIFF....", "nested": {"password": "hunter2", "keep": 1},
        "innocent": "sk-1234567890abcdefghij",
    }
    clean, dropped = sanitize_payload(dirty)
    blob = json.dumps(clean)
    check("clean keeps safe fields", clean["title"] == "Wi-Fi note" and clean["nested"] == {"keep": 1})
    check("all dangerous fields dropped",
          all(s not in blob for s in ("secret.txt", "gsk_", "hunter2", "voiceprint", "sk-1234"))
          and len(dropped) >= 8, f"dropped={dropped}")

    if not sync.ENCRYPTION_AVAILABLE:
        SKIP += 1
        print("  SKIP encryption/push/pull/command tests: cryptography not installed")
    else:
        print("== encryption roundtrip ==")
        server = FakeSupabase()
        laptop = make_client(tmp, "laptop-test", server.transport)
        phone = make_client(tmp, "android-test", server.transport)
        check("configured client enabled", laptop.enabled and laptop.status()["enabled"])
        row = laptop.make_record("facts", "fact-1", dirty, updated_at=1000.0)
        wire = json.dumps(row)
        check("ciphertext hides plaintext + secrets",
              "Wi-Fi note" not in wire and "gsk_" not in wire and "secret.txt" not in wire)
        check("decrypt roundtrip (same passphrase, other device)",
              phone.decrypt_payload("facts", "fact-1", row["envelope"])["title"] == "Wi-Fi note")
        wrong = make_client(tmp, "android-test", server.transport, passphrase="wrong passphrase")
        try:
            wrong.decrypt_payload("facts", "fact-1", row["envelope"])
            check("wrong passphrase rejected", False)
        except SyncError:
            check("wrong passphrase rejected", True)
        tampered = json.loads(json.dumps(row["envelope"]))
        tampered["ciphertext"] = tampered["ciphertext"][:-4] + "AAAA"
        try:
            phone.decrypt_payload("facts", "fact-1", tampered)
            check("tampered ciphertext rejected", False)
        except SyncError:
            check("tampered ciphertext rejected", True)
        for bad in ("messages", "voiceprints", "files", "action_log"):
            try:
                laptop.make_record(bad, "x", {})
                check(f"collection {bad!r} refused", False)
            except SyncError:
                check(f"collection {bad!r} refused", True)

        print("== mock HTTP push / pull / LWW apply ==")
        pushed = laptop.push_records([row])
        check("push ok via mock REST", pushed == {"enabled": True, "pushed": 1, "queued": 0}, str(pushed))
        check("server stored ciphertext only",
              "Wi-Fi note" not in json.dumps(list(server.rows.values())))
        remote = phone.pull_records()
        applied = phone.apply_remote(remote)
        check("phone applies decrypted fact",
              len(applied) == 1 and applied[0]["payload"]["content"] == "router in hall")
        check("own-device rows skipped", laptop.apply_remote(remote) == [])
        newer_local = {("facts", "fact-1"): {"updated_at": 2000.0, "device_id": "android-test"}}
        check("older remote loses LWW", phone.apply_remote(remote, newer_local) == [])
        tie_a = {"updated_at": 5.0, "device_id": "android-test"}
        tie_b = {"updated_at": 5.0, "device_id": "laptop-test"}
        check("LWW tie breaks by device_id deterministically",
              SyncClient.lww_winner(tie_a, tie_b) is tie_b
              and SyncClient.lww_winner(tie_b, tie_a) is tie_b)
        tomb = laptop.make_record("facts", "fact-1", {}, updated_at=3000.0, deleted=True)
        laptop.push_records([tomb])
        applied = phone.apply_remote(phone.pull_records())
        check("tombstone propagates", len(applied) == 1 and applied[0]["deleted"] is True)

        print("== offline queue ==")
        def dead_transport(*_args):
            raise ConnectionError("offline")
        offline = make_client(tmp, "laptop-test", dead_transport)
        queued_row = offline.make_record("reminders", "reminder-9", {"text": "call mum"})
        result = offline.push_records([queued_row])
        queue_file = Path(offline.settings["queue_path"])
        check("failed push queued", result["pushed"] == 0 and result["queued"] == 1)
        check("queue file holds ciphertext only",
              queue_file.exists() and "call mum" not in queue_file.read_text())
        check("status reports queue depth", offline.status()["queue_depth"] == 1)
        offline.transport = server.transport
        flushed = offline.flush_queue()
        check("flush drains queue when back online",
              flushed["flushed"] == 1 and flushed["remaining"] == 0, str(flushed))

        print("== HMAC cross-device commands ==")
        command = laptop.sign_command("open_app", {"app": "notepad", "api_key": "gsk_nope123456789"},
                                      target_device="android-test")
        check("command args sanitized", "api_key" not in command["args"])
        seen: set[str] = set()
        ok, _ = phone.verify_command(command, seen_nonces=seen)
        check("valid command verifies", ok)
        ok, reason = phone.verify_command(command, seen_nonces=seen)
        check("replay rejected", not ok and "replay" in reason)
        forged = dict(command, action="lock_pc")
        ok, reason = phone.verify_command(forged)
        check("tampered command rejected", not ok and "signature" in reason)
        expired = laptop.sign_command("ping", {}, ttl_sec=-10)
        ok, reason = phone.verify_command(expired)
        check("expired command rejected", not ok and "expired" in reason)
        wrong_target = laptop.sign_command("ping", {}, target_device="someone-else")
        ok, reason = phone.verify_command(wrong_target)
        check("wrong-target command rejected", not ok and "targets" in reason)

        print("== collect from MemoryStore-shaped object ==")
        class FakeStore:
            def list_facts(self, limit=50):
                return [{"id": 7, "title": "T", "content": "C", "file_path": "D:/x.txt", "tags": ""}]
            def get_pending_reminders(self):
                return [{"id": 3, "text": "stretch", "due_at": "2026-12-20T08:00:00"}]
        rows = laptop.collect_local_records(
            FakeStore(), routines=[{"id": "morning", "steps": ["weather"]}],
            settings_payload={"humour": 55, "openrouter_api_key": "sk-nope1234567890"},
            summaries=[{"id": "2026-12-19", "text": "quiet day"}],
        )
        check("collects facts/reminders/routines/settings/summaries",
              sorted(r["collection"] for r in rows)
              == ["facts", "reminders", "routines", "settings", "summaries"])
        check("collected rows carry no paths/keys",
              "D:/x.txt" not in json.dumps(rows) and "sk-nope" not in json.dumps(rows))

    print("== honest disabled fallback without cryptography ==")
    with mock.patch.object(sync, "ENCRYPTION_AVAILABLE", False):
        client = make_client(tmp, "laptop-test", FakeSupabase().transport)
        check("disabled, refuses plaintext", not client.enabled
              and "cryptography" in client.disabled_reason())
        check("push sends nothing", client.push_records([{"x": 1}])["pushed"] == 0)

    print("== schema + requirements ==")
    root = Path(__file__).resolve().parent
    sql = (root / "docs" / "supabase-schema.sql").read_text()
    check("schema enables RLS with policies",
          "enable row level security" in sql and "create policy" in sql)
    check("schema has no delete policy (tombstones instead)",
          "for delete" not in sql.lower())
    req = (root / "requirements.txt").read_bytes()
    req_text = req.decode("utf-16") if req.startswith(b"\xff\xfe") else req.decode()
    check("requirements notes cryptography", "cryptography" in req_text)

    print("== Android skeleton (XML valid, Kotlin structure sane; NOT compiled) ==")
    android = root / "android"
    required = [
        "settings.gradle.kts", "build.gradle.kts", "app/build.gradle.kts", "README.md",
        "app/src/main/AndroidManifest.xml",
        "app/src/main/res/xml/accessibility_service_config.xml",
        "app/src/main/java/com/jet/assistant/MainActivity.kt",
        "app/src/main/java/com/jet/assistant/orb/OrbView.kt",
        "app/src/main/java/com/jet/assistant/service/FloatingOrbService.kt",
        "app/src/main/java/com/jet/assistant/service/WakeForegroundService.kt",
        "app/src/main/java/com/jet/assistant/service/JetAccessibilityService.kt",
        "app/src/main/java/com/jet/assistant/brain/BrainRouter.kt",
        "app/src/main/java/com/jet/assistant/sync/SyncClient.kt",
    ]
    for rel in required:
        check(f"exists {rel}", (android / rel).exists())
    for xml_file in android.rglob("*.xml"):
        try:
            ET.parse(xml_file)
            check(f"XML valid {xml_file.name}", True)
        except ET.ParseError as exc:
            check(f"XML valid {xml_file.name}", False, str(exc))
    manifest = (android / "app/src/main/AndroidManifest.xml").read_text()
    for token in ("SYSTEM_ALERT_WINDOW", "FOREGROUND_SERVICE_MICROPHONE", "RECORD_AUDIO",
                  "BIND_ACCESSIBILITY_SERVICE", "FloatingOrbService",
                  "WakeForegroundService", "JetAccessibilityService"):
        check(f"manifest declares {token}", token in manifest)
    import re as _re
    for kt in android.rglob("*.kt"):
        # Strip comments + string literals so parens/braces inside prose
        # don't count; what remains must balance structurally.
        text = _re.sub(r"/\*.*?\*/", "", kt.read_text(), flags=_re.S)
        text = _re.sub(r'"""(?:.|\n)*?"""', '""', text)
        text = _re.sub(r'"(?:\\.|[^"\\])*"', '""', text)  # before // (URLs!)
        text = _re.sub(r"//[^\n]*", "", text)
        check(f"Kotlin braces balanced {kt.name}",
              text.count("{") == text.count("}") and text.count("(") == text.count(")"),
              f"{{={text.count('{')} }}={text.count('}')} (={text.count('(')} )={text.count(')')}")
    brain = (android / "app/src/main/java/com/jet/assistant/brain/BrainRouter.kt").read_text()
    check("BrainRouter order Groq>Gemini>OpenRouter, no qwen model",
          brain.index("api.groq.com") < brain.index("generativelanguage")
          < brain.index("openrouter.ai") and "qwen/" not in brain.lower())
    check("BrainRouter Gemini/OpenRouter non-personal only",
          brain.count("!personal") >= 2)
    a11y = (android / "app/src/main/java/com/jet/assistant/service/JetAccessibilityService.kt").read_text()
    check("accessibility tap/type confirm-gated, passwords excluded",
          "confirmAction" in a11y and "isPassword" in a11y)

    print(f"\nBRICK6: {PASS} passed, {FAIL} failed, {SKIP} skipped")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
