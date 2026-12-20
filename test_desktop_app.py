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
check("css app paints exact color-key black",
      "html.jet-app" in css and "background: #000 !important" in css)
check("css app no scrollbars", "overflow: hidden !important" in css
      and "::-webkit-scrollbar" in css and "scrollbar-width: none" in css)
check("css app hides panels/cards/inputs",
      all(f"html.jet-app {sel}" in css for sel in
          (".panel", ".card", "select", "input", ".transcript-feed")))
check("css confirm card dark not keyed",
      "html.jet-app .confirm-banner" in css and "#1a1508" in css)
appjs = (ROOT / "static" / "app.js").read_text()
check("canvas fills pure black in app mode",
      'jetAppMode' in appjs and 'ctx.fillStyle = "#000"' in appjs)
check("hud bars skipped in app mode", "if (!jetAppMode)" in appjs)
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




# 13. Win32 color-key transparency (mocked user32, Linux-safe)
check("mini orb 160px", (da.MINI_W, da.MINI_H) == (160, 160))
check("key color pure black", da.KEY_COLOR_HEX == "#000000"
      and da.KEY_COLORREF == 0)
check("window bg is key color (no white flash)",
      kw["background_color"] == da.KEY_COLOR_HEX)

class FakeUser32:
    def __init__(self):
        self.calls = []
        self.exstyle = {}
    def GetWindowLongPtrW(self, hwnd, idx):
        self.calls.append(("get", hwnd, idx)); return self.exstyle.get(hwnd, 0)
    def SetWindowLongPtrW(self, hwnd, idx, val):
        self.calls.append(("set", hwnd, idx, val)); self.exstyle[hwnd] = val
        return val
    def SetLayeredWindowAttributes(self, hwnd, key, alpha, flags):
        self.calls.append(("key", hwnd, key, alpha, flags)); return 1
    def SetWindowPos(self, *a):
        self.calls.append(("pos",) + a); return 1
    def FindWindowW(self, cls, title):
        self.calls.append(("find", title)); return 777

fake = FakeUser32()
ok = da.apply_color_key_transparency(hwnd=1234, user32=fake,
                                     enum_children=False)
check("color-key applied", ok is True)
check("layered+topmost exstyle set",
      fake.exstyle[1234] & da.WS_EX_LAYERED
      and fake.exstyle[1234] & da.WS_EX_TOPMOST)
check("LWA_COLORKEY black 255",
      ("key", 1234, 0, 255, da.LWA_COLORKEY) in fake.calls)
fake2 = FakeUser32()
check("hwnd found by title", da.find_window_hwnd(user32=fake2) == 777)
check("non-windows no-op honest",
      da.apply_color_key_transparency(hwnd=1, user32=None) is False
      or da.os.name == "nt")

# set_mode reapplies transparency after resize
app = da.DesktopApp(webview_module=mock.MagicMock())
app.window = mock.MagicMock(); app.screen_w, app.screen_h = 1920, 1080
with mock.patch.object(app, "apply_transparency", return_value=True) as at:
    app.set_mode(mini=True)
    check("shrink reapplies color key", at.called)
    check("shrink resize 160", app.window.resize.call_args[0] == (160, 160))
    mx, my = app.window.move.call_args[0]
    check("mini bottom-right above taskbar",
          mx == 1920 - 160 - da.MARGIN and my == 1080 - 160 - da.MARGIN - 48)

# 14. Bulletproof transparency layers (mocked)
# 14a WebView2 DefaultBackgroundColor alpha=0 via native control tree
class FakeColor:
    def __init__(self, a, r, g, b): self.a, self.r, self.g, self.b = a, r, g, b
class FakeWebView2:
    def __init__(self): self.DefaultBackgroundColor = "opaque-white"
class FakePanel:
    def __init__(self, kids): self.Controls = kids
wv = FakeWebView2()
form = FakePanel([FakePanel([wv])])  # nested like WinForms>panel>WebView2
ok = da.set_webview2_transparent_background(
    native=form, color_factory=lambda a, r, g, b: FakeColor(a, r, g, b))
check("webview2 alpha0 set nested", ok is True
      and isinstance(wv.DefaultBackgroundColor, FakeColor)
      and wv.DefaultBackgroundColor.a == 0)
check("webview2 alpha no native honest",
      da.set_webview2_transparent_background(native=None) is False)
check("webview2 alpha no control honest",
      da.set_webview2_transparent_background(
          native=FakePanel([]),
          color_factory=lambda *a: FakeColor(*a)) is False)

# 14b Recursive descendant HWND keying (grandchildren included)
class FakeUser32Tree(FakeUser32):
    def EnumChildWindows(self, hwnd, cb, lparam):
        for child in (2001, 2002, 2003):  # incl. nested WebView2 HWNDs
            cb(child, lparam)
        return 1
tree = FakeUser32Tree()
ok = da.apply_color_key_transparency(hwnd=1000, user32=tree)
check("color-key recursive descendants", ok is True and all(
    ("key", h, 0, 255, da.LWA_COLORKEY) in tree.calls
    for h in (1000, 2001, 2002, 2003)))

# 14c Ellipse region fallback math + apply
check("ellipse bounds exclusive +1",
      da.ellipse_region_bounds(160, 160) == (0, 0, 161, 161)
      and da.ellipse_region_bounds(560, 560) == (0, 0, 561, 561))
check("circle env toggle", da.circle_fallback_enabled({"JET_AURA_CIRCLE": "1"})
      and not da.circle_fallback_enabled({}))
class FakeUser32Rgn(FakeUser32):
    def CreateEllipticRgn(self, l, t, r, b):
        self.calls.append(("rgn", l, t, r, b)); return 999
    def SetWindowRgn(self, hwnd, rgn, redraw):
        self.calls.append(("setrgn", hwnd, rgn, redraw)); return 1
rgn_u = FakeUser32Rgn()
ok = da.apply_circle_region(hwnd=55, user32=rgn_u, width=160, height=160)
check("circle region applied", ok is True
      and ("rgn", 0, 0, 161, 161) in rgn_u.calls
      and ("setrgn", 55, 999, True) in rgn_u.calls)

# 14d Orchestration: status logged, circle auto when key fails, periodic
app = da.DesktopApp(webview_module=mock.MagicMock())
app.window = mock.MagicMock()
with mock.patch.object(da, "set_webview2_transparent_background",
                       return_value=True), \
     mock.patch.object(da, "apply_color_key_transparency",
                       return_value=False), \
     mock.patch.object(da, "apply_circle_region",
                       return_value=True) as circ:
    check("apply layers + circle auto-fallback",
          app.apply_transparency() is True and circ.called
          and app.transparency_status["circle_region"] is True
          and app.transparency_status["webview2_alpha"] is True)
    check("api transparency_check", da.JetApi(app).transparency_check()
          ["color_key"] is False)
sleeps, applies = [], []
class FakeThread:
    def __init__(self, target): self.target = target
    def start(self): self.target()
with mock.patch.object(app, "apply_transparency",
                       side_effect=lambda: applies.append(1) or True):
    app.schedule_transparency_reapply(
        delays=(0, 0.5, 2, 10), sleep_fn=sleeps.append,
        thread_factory=lambda target: FakeThread(target))
check("periodic reapply first 10s", len(applies) == 4
      and abs(sum(sleeps) - 10) < 0.01)
check("css pseudo/status killed", "body::before" in css
      and ".status-line" in css)
check("tray transparency check item",
      "Transparency check" in (ROOT / "desktop_app.py").read_text())

print()
if FAIL:
    print(f"DESKTOP: FAIL ({len(FAIL)}): {FAIL}")
    raise SystemExit(1)
print("DESKTOP:0 PASS")
