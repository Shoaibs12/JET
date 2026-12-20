"""Desktop app tests (mocked, Linux-safe, no keys, no browser).

Covers: backend adopt/spawn/health, single instance, frameless transparent
always-on-top aura window config, mini/expand geometry, shutdown kills only
spawned backend tree, bat launchers exist and never open a browser, app-mode
CSS/bridge hide every panel (just the quantum aura).
Run: python test_desktop_app.py
"""
import pathlib
import sys
import tempfile
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import desktop_app as da  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent
FAIL = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        FAIL.append(name)


# 1. Window config: frameless, transparent, on-top, aura only, internal URL
kw = da.window_kwargs(1920, 1080)
check("frameless", kw["frameless"] is True)
check("transparent", kw["transparent"] is True)
check("always on top", kw["on_top"] is True)
check("no shadow/frame", kw["shadow"] is False and kw["resizable"] is False)
check("app mode url internal", kw["url"].endswith("/?app=1")
      and "127.0.0.1:8765" in kw["url"])
check("expanded centred", (kw["x"], kw["y"]) == ((1920 - 560) // 2, (1080 - 560) // 2))

# 2. Mini-orb geometry bottom-right + saved position clamped
x, y = da.mini_position(1920, 1080)
check("mini bottom-right above taskbar",
      x == 1920 - da.MINI_W - da.MARGIN and y < 1080 - da.MINI_H)
check("mini saved clamped",
      da.mini_position(800, 600, {"mini_x": 99999, "mini_y": -5})
      == (800 - da.MINI_W, 0))

# 3. Backend adopt: healthy already -> no spawn, adopted=True
spawned = []
proc, adopted = da.ensure_backend(
    healthy_fn=lambda: True,
    spawn_fn=lambda: spawned.append(1))
check("adopt existing backend", adopted is True and proc is None and not spawned)

# 4. Backend spawn + health wait
class FakeProc:
    pid = 4242
    def poll(self):
        return None

calls = {"n": 0}
def flaky_health():
    calls["n"] += 1
    return calls["n"] >= 3  # unhealthy, spawn, then healthy

proc, adopted = da.ensure_backend(
    healthy_fn=flaky_health, spawn_fn=lambda: FakeProc(),
    sleep_fn=lambda s: None)
check("spawn then healthy", adopted is False and isinstance(proc, FakeProc))

# 5. Spawn is hidden (no console) and runs server.py
with mock.patch.object(da.subprocess, "Popen") as popen:
    popen.return_value = FakeProc()
    da.spawn_backend()
    argv, kwargs = popen.call_args
    check("spawn server.py", argv[0][1].endswith("server.py"))
    check("spawn no stdin/stdout console",
          kwargs["stdout"] is da.subprocess.DEVNULL
          and kwargs["stdin"] is da.subprocess.DEVNULL)

# 6. Single instance lock
with tempfile.TemporaryDirectory() as td:
    lock_path = pathlib.Path(td) / "jet.lock"
    a, b = da.SingleInstance(lock_path), da.SingleInstance(lock_path)
    check("first instance acquires", a.acquire() is True)
    check("second instance blocked", b.acquire() is False)
    a.release()
    c = da.SingleInstance(lock_path)
    check("lock reusable after release", c.acquire() is True)
    c.release()

# 7. Shutdown kills spawned tree, never adopted backend
app = da.DesktopApp(webview_module=mock.MagicMock())
app.backend_proc = FakeProc()
app.backend_adopted = False
with mock.patch.object(da, "kill_process_tree") as kill:
    app.shutdown()
    check("shutdown kills spawned backend", kill.called)
app.backend_proc = FakeProc()
app.backend_adopted = True
with mock.patch.object(da, "kill_process_tree") as kill:
    app.shutdown()
    check("shutdown spares adopted backend", not kill.called)

# 8. Mode switching resizes/moves window + notifies JS
app = da.DesktopApp(webview_module=mock.MagicMock())
app.window = mock.MagicMock()
app.screen_w, app.screen_h = 1920, 1080
app.set_mode(mini=True)
check("mini resize", app.window.resize.call_args[0] == (da.MINI_W, da.MINI_H))
app.set_mode(mini=False)
check("expand resize",
      app.window.resize.call_args[0] == (da.EXPANDED_W, da.EXPANDED_H))
check("js api expand/shrink", da.JetApi(app).shrink() == {"mode": "mini"}
      and da.JetApi(app).expand() == {"mode": "expanded"})

# 9. Missing pywebview -> honest help, no browser
try:
    with mock.patch.dict(sys.modules, {"webview": None}):
        da.import_webview()
    check("missing pywebview raises help", False)
except RuntimeError as exc:
    msg = str(exc)
    check("missing pywebview raises help",
          "install_jet_app.bat" in msg and "will not open a browser" in msg)

# 10. Bat launchers: exist, pythonw app, never open browser/localhost page
for name in ("run_jet_app.bat", "install_jet_app.bat", "install_autostart.bat"):
    text = (ROOT / name).read_text(encoding="utf-8", errors="ignore")
    check(f"{name} exists + desktop_app", "desktop_app.py" in text)
    check(f"{name} no browser launch",
          "Start-Process 'http" not in text and 'start "" "http' not in text
          and "127.0.0.1:8765\"" not in text.replace(" ", ""))
run_bat = (ROOT / "run_jet_app.bat").read_text()
check("run bat uses pythonw", "pythonw.exe" in run_bat)
check("run bat installs pywebview if missing", "pywebview" in run_bat)
inst = (ROOT / "install_jet_app.bat").read_text()
check("install bat shortcuts Desktop+StartMenu",
      "GetFolderPath('Desktop')" in inst and "GetFolderPath('Programs')" in inst
      and "JET.lnk" in inst)

# 11. App-mode UI: just the aura (CSS hides panels/bars, transparent)
css = (ROOT / "static" / "styles.css").read_text()
check("css app transparent", "html.jet-app" in css and "transparent !important" in css)
for sel in (".topbar", ".panel-left", ".panel-right", ".controls-bar",
            ".orb-header"):
    check(f"css hides {sel}", f"html.jet-app {sel}" in css)
bridge = (ROOT / "static" / "app-bridge.js").read_text()
check("bridge app-mode only", '?app=1' in bridge.replace('"', "'")
      or 'params.get("app")' in bridge)
check("bridge shrink after greeting + wake expand",
      "shrinkSoon" in bridge and "listening" in bridge and "expand()" in bridge)
check("bridge click expand / drag move",
      "move_by" in bridge and "wasClick" in bridge)
index = (ROOT / "static" / "index.html").read_text()
check("index loads app-bridge", "app-bridge.js" in index)

# 12. Requirements carry app deps, UTF-8
req = (ROOT / "requirements.txt").read_bytes()
req.decode("utf-8")  # raises if not UTF-8
check("requirements pywebview/pystray/Pillow",
      all(s in req.decode() for s in ("pywebview", "pystray", "Pillow")))

print()
if FAIL:
    print(f"DESKTOP: FAIL ({len(FAIL)}): {FAIL}")
    raise SystemExit(1)
print("DESKTOP:0 PASS")
