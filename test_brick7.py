"""Brick 7 tests: screen understanding, UIA helpers, perf guards, setup wizard logic.

Fully mocked: no display, no OCR binary, no network, no real keys.
Run: python test_brick7.py
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import types

sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import perf, screen, setup as setup_mod
from core.screen import Screenshot
from core.windows_ctrl import (
    find_uia_element,
    invoke_uia_element,
    set_uia_element_value,
    uia_backend_status,
)

PASS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS
    assert cond, f"FAIL {name}: {detail}"
    PASS += 1
    print(f"  ok {name}")


def fake_shot() -> Screenshot:
    return Screenshot(png_bytes=b"\x89PNG-fake", width=1280, height=720, source="mock")


def ocr_ok(text: str):
    return lambda _png: {"ok": True, "available": True, "text": text, "error": None}


CFG_NO_VISION = {"providers": {"order": ["groq", "gemini", "openrouter", "ollama"],
                               "groq": {"enabled": True}, "gemini": {"enabled": True},
                               "openrouter": {"enabled": True}, "ollama": {"enabled": True}}}
CFG_VISION = {**CFG_NO_VISION, "screen": {"vision_model": "mock-vision-model"}}


def test_capture_and_ocr_mocks() -> None:
    print("[capture/ocr]")
    raw = types.SimpleNamespace(size=(1920, 1080), rgb=b"rgb", bgra=b"bgra")
    fake_mss = types.SimpleNamespace(
        mss=lambda: _Ctx(types.SimpleNamespace(monitors=[{}, {}], grab=lambda m: raw)),
        tools=types.SimpleNamespace(to_png=lambda rgb, size: b"\x89PNG-mock"),
    )
    shot = screen.capture_screenshot(_mss_module=fake_mss, _image_module=_NoImage())
    check("mss capture", shot.png_bytes == b"\x89PNG-mock" and shot.width == 1920 and shot.source == "mss")

    fake_tess = types.SimpleNamespace(image_to_string=lambda img: "Hello   JET\nSecond line")
    fake_pil = types.SimpleNamespace(open=lambda buf: object())
    ocr = screen.ocr_image(b"png", _pytesseract_module=fake_tess, _image_module=fake_pil)
    check("ocr mock", ocr["ok"] and "Hello JET" in ocr["text"])

    def boom(_img):
        raise RuntimeError("tesseract binary missing")
    ocr_bad = screen.ocr_image(b"png", _pytesseract_module=types.SimpleNamespace(image_to_string=boom),
                               _image_module=fake_pil)
    check("ocr honest unavailable", not ocr_bad["ok"] and not ocr_bad["available"]
          and "No image left" in ocr_bad["error"])


class _Ctx:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, *a):
        return False


class _NoImage:
    """PIL stand-in whose open() fails -> downscale passes bytes through."""

    @staticmethod
    def open(_buf):
        raise RuntimeError("no pil in test")


def test_sensitive_guard() -> None:
    print("[sensitive guard]")
    s = screen.detect_sensitive_content("Enter your password to continue", "Sign in")
    check("password detected", s["sensitive"] and "password" in s["categories"])
    s = screen.detect_sensitive_content("Account balance 12,340. Card 4111 1111 1111 1111")
    check("banking+card detected", s["sensitive"] and "banking" in s["categories"])
    s = screen.detect_sensitive_content("Your verification code is ready")
    check("otp detected", "one_time_code" in s["categories"])
    s = screen.detect_sensitive_content("Weather in Nagpur: 31C, partly cloudy")
    check("benign screen passes", not s["sensitive"])
    red = screen.redact_sensitive_text("mail me at a.b@example.com card 4111 1111 1111 1111 id 123456789")
    check("redaction", "example.com" not in red and "4111" not in red and "123456789" not in red, red)


def test_read_describe_flow() -> None:
    print("[read/describe]")
    res = screen.read_screen(confirmed=False, capture_fn=fake_shot, ocr_fn=ocr_ok("hi"))
    check("unconfirmed read refused", not res["ok"] and res["needs_confirmation"]
          and "Privacy" in res["message"])

    res = screen.read_screen(confirmed=True, capture_fn=fake_shot,
                             ocr_fn=ocr_ok("Inbox: 3 unread. Meeting at 5pm."))
    check("local read ok", res["ok"] and res["data"]["image_sent"] is False
          and "Meeting" in res["data"]["text"])

    res = screen.read_screen(confirmed=True, capture_fn=fake_shot,
                             ocr_fn=ocr_ok("Enter your password"))
    check("sensitive read withheld", not res["ok"] and res["needs_confirmation"]
          and res["data"]["text_withheld"] and "password" in res["data"]["categories"])

    res = screen.read_screen(confirmed=True, confirm_sensitive=True, capture_fn=fake_shot,
                             ocr_fn=ocr_ok("Password field is empty"))
    check("sensitive read after 2nd confirm", res["ok"] and res["data"]["sensitive"])

    # No vision model configured -> local OCR summary, image stays home.
    res = screen.describe_screen(confirmed=True, cfg=CFG_NO_VISION, capture_fn=fake_shot,
                                 ocr_fn=ocr_ok("Editor open. main.py line 42."))
    check("describe local fallback", res["ok"] and res["data"]["method"] == "local_ocr_summary"
          and res["data"]["image_sent"] is False and "main.py" in res["message"])

    # Vision configured -> provider must be groq even if gemini leads the order.
    cfg = json.loads(json.dumps(CFG_VISION))
    cfg["providers"]["order"] = ["gemini", "openrouter", "groq", "ollama"]
    calls = []

    def fake_vision(png, question, provider, model):
        calls.append((provider, model))
        return "A code editor is open."

    res = screen.describe_screen("what app?", confirmed=True, cfg=cfg, capture_fn=fake_shot,
                                 ocr_fn=ocr_ok("Editor"), vision_fn=fake_vision)
    check("vision via groq only", res["ok"] and calls == [("groq", "mock-vision-model")]
          and res["data"]["image_sent"] is True)

    # Sensitive screen blocks vision before any call.
    calls.clear()
    res = screen.describe_screen(confirmed=True, cfg=cfg, capture_fn=fake_shot,
                                 ocr_fn=ocr_ok("Net banking: account balance"),
                                 vision_fn=fake_vision)
    check("sensitive blocks vision", not res["ok"] and calls == []
          and res["data"]["image_sent"] is False)

    # OCR unavailable + no vision model -> honest failure.
    res = screen.describe_screen(confirmed=True, cfg=CFG_NO_VISION, capture_fn=fake_shot,
                                 ocr_fn=lambda _p: {"ok": False, "available": False,
                                                    "text": "", "error": "OCR unavailable: x"})
    check("describe honest unavailable", not res["ok"] and "vision model" in res["message"])


class FakeElement:
    def __init__(self, name, control_type="Button", children=None):
        self._name = name
        self.control_type = control_type
        self._children = children or []
        self.invoked = False
        self.value = None

    def window_text(self):
        return self._name

    def children(self):
        return list(self._children)

    def invoke(self):
        self.invoked = True

    def set_edit_text(self, text):
        self.value = text


def test_uia_helpers() -> None:
    print("[uia]")
    save = FakeElement("Save")
    search = FakeElement("Search box", "Edit")
    password = FakeElement("Password", "Edit")
    root = FakeElement("App", "Window", [FakeElement("Toolbar", "ToolBar", [save]), search, password])

    found = find_uia_element("save", root=root)
    check("uia find", found["ok"] and found["data"]["element"]["name"] == "Save")
    found.pop("_element", None)
    check("uia find missing", not find_uia_element("nope", root=root)["ok"])

    res = invoke_uia_element("Save", root=root)
    check("uia invoke", res["ok"] and save.invoked and res["method"] == "invoke_pattern")

    res = set_uia_element_value("Search box", "hello jet", root=root)
    check("uia set value", res["ok"] and search.value == "hello jet"
          and "hello jet" not in json.dumps(res))  # value never echoed

    res = set_uia_element_value("Password", "hunter2", root=root)
    check("uia refuses password field", not res["ok"] and password.value is None)

    status = uia_backend_status()
    check("uia status honest", "available" in status and "backend" in status)


def test_perf() -> None:
    print("[perf]")
    ok = perf.evaluate_perf(perf.collect_perf_snapshot(
        {"cpu_percent": 20, "ram_percent": 55, "jet_ram_mb": 220}, fps=60, density="medium"))
    check("perf ok", ok["level"] == "ok" and ok["suggested_orb_density"] == "medium")

    warn = perf.evaluate_perf(perf.collect_perf_snapshot(
        {"cpu_percent": 85, "ram_percent": 88, "jet_ram_mb": 700}, fps=35, density="high"))
    check("perf warn + degrade high->medium", warn["level"] == "warn"
          and warn["suggested_orb_density"] == "medium" and warn["suggestions"])

    crit = perf.evaluate_perf(perf.collect_perf_snapshot(
        {"cpu_percent": 97, "ram_percent": 95, "jet_ram_mb": 1200}, fps=15, density="medium"))
    check("perf critical + degrade to low", crit["level"] == "critical"
          and crit["suggested_orb_density"] == "low")

    # Unload hooks: registered fake runs; unknown name reported; pressure gate.
    ran = []
    perf.register_unload_hook("fake_model", lambda: ran.append(True) or True)
    try:
        out = perf.unload_models(["fake_model", "missing_model"])
        check("unload hooks", ran == [True] and out["results"]["fake_model"]["unloaded"]
              and not out["results"]["missing_model"]["ok"])
        check("no unload when ok", perf.maybe_unload_on_pressure(ok) is None)
    finally:
        perf.unregister_unload_hook("fake_model")

    posts = []
    assert perf.unload_ollama_model(url="http://localhost:11434", model="phi4-mini",
                                    _post=lambda url, payload: posts.append((url, payload)))
    check("ollama unload local", posts and posts[0][1]["keep_alive"] == 0)
    try:
        perf.unload_ollama_model(url="http://example.com:11434", model="x", _post=lambda u, p: None)
        raise AssertionError("non-local ollama url accepted")
    except ValueError:
        check("ollama unload refuses remote", True)

    expanded = perf.build_expanded_diagnostics(
        {"ok": True}, stats={"cpu_percent": 10, "ram_percent": 40, "jet_ram_mb": 200},
        fps=60, density="medium",
        screen_status={"ocr_available": False}, setup_status={"complete": False})
    check("expanded diagnostics", expanded["perf"]["level"] == "ok"
          and expanded["screen"]["ocr_available"] is False
          and "local_stt" in expanded["unload_hooks"])


def test_setup_logic() -> None:
    print("[setup]")
    with tempfile.TemporaryDirectory() as tmp:
        env_path = Path(tmp) / ".env"
        env_path.write_text("# keep me\nOTHER=value\nGROQ_API_KEY=old-key\n", encoding="utf-8")
        updates = []
        res = setup_mod.apply_setup(
            {"keys": {"groq": "gsk_test123", "GEMINI_API_KEY": "gem-key-1"},
             "location": {"city": "Pune, Maharashtra", "timezone": "Asia/Kolkata"}},
            env_path=env_path, update_config_fn=updates.append)
        text = env_path.read_text(encoding="utf-8")
        check("setup saves keys", res["saved_keys"] == ["GEMINI_API_KEY", "GROQ_API_KEY"]
              and "GROQ_API_KEY=gsk_test123" in text and "OTHER=value" in text
              and "# keep me" in text and "old-key" not in text)
        check("setup never echoes keys", "gsk_test123" not in json.dumps(res)
              and "gem-key-1" not in json.dumps(res))
        check("setup location patch", updates == [{"weather": {"city": "Pune, Maharashtra",
                                                                "timezone": "Asia/Kolkata"}}]
              and res["location_saved"])
        status = setup_mod.setup_status(env_path, cfg={"weather": {"city": "Pune"}})
        check("setup status booleans", status["keys_present"]["GROQ_API_KEY"]
              and not status["keys_present"]["OPENROUTER_API_KEY"] and status["complete"])

        for bad in ({"keys": {"GROQ_API_KEY": "a b"}},
                    {"keys": {"GROQ_API_KEY": "x\nEVIL=1"}},
                    {"keys": {"AWS_SECRET": "nope"}},
                    {"location": {"latitude": 10}}):
            try:
                setup_mod.apply_setup(bad, env_path=env_path, update_config_fn=updates.append)
                raise AssertionError(f"bad payload accepted: {bad}")
            except ValueError:
                pass
        check("setup rejects injection/unknown keys", True)


def test_registry_and_installer_files() -> None:
    print("[registry/installer]")
    from core.tools import TOOLS_REGISTRY, get_llm_tool_schemas

    for name in ("read_screen", "describe_screen"):
        check(f"{name} whitelisted+confirm", name in TOOLS_REGISTRY
              and TOOLS_REGISTRY[name].confirm_required)
    schema_names = {s["function"]["name"] for s in get_llm_tool_schemas()}
    check("schemas include screen tools", {"read_screen", "describe_screen"} <= schema_names)

    root = Path(__file__).resolve().parent
    override = json.loads((root / "installer" / "tauri-bundle-override.json").read_text())
    check("nsis override valid", override["bundle"]["targets"] == ["nsis"]
          and override["bundle"]["windows"]["nsis"]["installMode"] == "currentUser")
    for rel in ("docs/INSTALLER.md", "installer/install.ps1", "installer/install.bat",
                "static/setup.html", "static/setup.js"):
        check(f"exists {rel}", (root / rel).exists())
    setup_js = (root / "static" / "setup.js").read_text()
    check("setup js no browser key storage", "localStorage" not in setup_js
          and "/api/setup" in setup_js and "/api/providers/test" in setup_js)


if __name__ == "__main__":
    test_capture_and_ocr_mocks()
    test_sensitive_guard()
    test_read_describe_flow()
    test_uia_helpers()
    test_perf()
    test_setup_logic()
    test_registry_and_installer_files()
    print(f"\nBRICK7 PASS ({PASS} checks)")
