"""JET desktop app — just the quantum aura, no browser, no localhost visible.

Double-click path (run_jet_app.bat -> pythonw desktop_app.py):
  1. Single-instance lock (second launch exits quietly).
  2. Backend (server.py) runs hidden as a subprocess on 127.0.0.1:8765 —
     internal only. If a healthy backend already owns the port, adopt it
     (and never kill it on exit; we only kill a backend we spawned).
  3. A frameless, always-on-top pywebview window (Edge WebView2 on Windows)
     shows ONLY the quantum orb/aura. NOTE: pywebview transparent=True is
     documented "Not supported on Windows" — WebView2 paints an opaque
     page, which showed up as a big black square (20 Dec screenshots).
     Real transparency here is Win32: the page paints exact pure black
     (#000) everywhere except the aura, and apply_color_key_transparency()
     turns the window into a layered window keying #000 to see-through
     (keyed pixels are also click-through). No frame, no panels, no bars.
     Boot: expanded orb for the greeting, then it shrinks to a mini-orb
     overlay bottom-right. Wake phrase / click expands it again
     (static/app-bridge.js drives this via the JS API below).
  4. Optional tray icon (pystray, guarded): Expand / Mini orb / Quit.
  5. Clean shutdown kills the backend process tree we spawned.

If pywebview or WebView2 is missing we say so plainly with install steps.
We NEVER silently open a browser; that only happens if the user explicitly
passes --browser-fallback.

No Rust/Tauri needed for this path. src-tauri/ remains the future shell.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765
APP_URL = f"http://{HOST}:{PORT}/?app=1"  # internal only; never shown to user
HEALTH_URL = f"http://{HOST}:{PORT}/health"

EXPANDED_W, EXPANDED_H = 560, 560
MINI_W, MINI_H = 160, 160
MARGIN = 24  # px from screen edge for the mini-orb (above taskbar approx.)

STATE_FILE = BASE_DIR / ".jet_app_state.json"
LOCK_FILE = BASE_DIR / ".jet_app.lock"
LOG_FILE = BASE_DIR / "jet_app.log"


def log(msg: str) -> None:
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


# --------------------------------------------------------------------------
# Backend lifecycle
# --------------------------------------------------------------------------

def backend_healthy(timeout: float = 1.5, opener=None) -> bool:
    """True if a JET backend already answers /health on the internal port."""
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(HEALTH_URL, timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def spawn_backend(popen=None, python_exe: str | None = None):
    """Start server.py hidden (no console window on Windows)."""
    popen = popen or subprocess.Popen
    exe = python_exe or sys.executable
    # Prefer pythonw.exe next to the current interpreter so no console shows
    # even if we were launched with python.exe.
    if os.name == "nt" and exe.lower().endswith("python.exe"):
        candidate = Path(exe).with_name("pythonw.exe")
        if candidate.exists():
            exe = str(candidate)
    kwargs: dict = {
        "cwd": str(BASE_DIR),
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    env = dict(os.environ)
    for var in ("OMP_NUM_THREADS", "MKL_NUM_THREADS",
                "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env.setdefault(var, "4")
    kwargs["env"] = env
    proc = popen([exe, str(BASE_DIR / "server.py")], **kwargs)
    log(f"backend spawned pid={getattr(proc, 'pid', '?')}")
    return proc


def ensure_backend(wait_seconds: float = 60.0, healthy_fn=None,
                   spawn_fn=None, sleep_fn=None):
    """Adopt a running backend or spawn one and wait for /health.

    Returns (proc_or_None, adopted_bool). proc is None when adopted.
    Raises RuntimeError if the backend never becomes healthy.
    """
    healthy_fn = healthy_fn or backend_healthy
    spawn_fn = spawn_fn or spawn_backend
    sleep_fn = sleep_fn or time.sleep
    if healthy_fn():
        log("adopted existing backend on internal port")
        return None, True
    proc = spawn_fn()
    deadline = time.time() + wait_seconds
    while time.time() < deadline:
        if healthy_fn():
            return proc, False
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(
                "JET backend exited during startup. Check jet_app.log / "
                "run server.py once in a terminal to see the error.")
        sleep_fn(0.4)
    kill_process_tree(proc)
    raise RuntimeError("JET backend did not become healthy in time.")


def kill_process_tree(proc) -> None:
    """Kill proc and all children (venv launcher stub spawns a real child)."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    try:
        import psutil  # already a JET dependency

        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.terminate()
            except Exception:
                pass
        try:
            parent.terminate()
        except Exception:
            pass
        gone, alive = psutil.wait_procs([parent, *children], timeout=5)
        for p in alive:
            try:
                p.kill()
            except Exception:
                pass
        log(f"backend tree killed pid={pid}")
        return
    except Exception:
        pass
    # Fallback without psutil.
    try:
        if os.name == "nt" and pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
        else:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
    except Exception:
        pass


# --------------------------------------------------------------------------
# Single instance
# --------------------------------------------------------------------------

class SingleInstance:
    """File lock; second launch detects the first and exits."""

    def __init__(self, lock_path: Path = LOCK_FILE):
        self.lock_path = Path(lock_path)
        self._fh = None

    def acquire(self) -> bool:
        try:
            self._fh = self.lock_path.open("a+")
            if os.name == "nt":
                import msvcrt

                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(),
                            fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fh.seek(0)
            self._fh.truncate()
            self._fh.write(str(os.getpid()))
            self._fh.flush()
            return True
        except (OSError, IOError):
            if self._fh:
                try:
                    self._fh.close()
                except Exception:
                    pass
                self._fh = None
            return False

    def release(self) -> None:
        if self._fh:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


# --------------------------------------------------------------------------
# Window geometry / state
# --------------------------------------------------------------------------

def screen_size() -> tuple[int, int]:
    if os.name == "nt":
        try:
            import ctypes

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        except Exception:
            pass
    return 1920, 1080


def mini_position(screen_w: int, screen_h: int,
                  saved: dict | None = None) -> tuple[int, int]:
    """Bottom-right mini-orb position (saved drag position wins, clamped)."""
    if saved and isinstance(saved.get("mini_x"), int) \
            and isinstance(saved.get("mini_y"), int):
        x = min(max(0, saved["mini_x"]), max(0, screen_w - MINI_W))
        y = min(max(0, saved["mini_y"]), max(0, screen_h - MINI_H))
        return x, y
    return (max(0, screen_w - MINI_W - MARGIN),
            max(0, screen_h - MINI_H - MARGIN - 48))  # above taskbar


def expanded_position(screen_w: int, screen_h: int) -> tuple[int, int]:
    return (max(0, (screen_w - EXPANDED_W) // 2),
            max(0, (screen_h - EXPANDED_H) // 2))


def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
    except OSError:
        pass


def window_kwargs(screen_w: int, screen_h: int) -> dict:
    """pywebview create_window kwargs: frameless transparent aura only."""
    x, y = expanded_position(screen_w, screen_h)
    return {
        "title": "JET",
        "url": APP_URL,
        "width": EXPANDED_W,
        "height": EXPANDED_H,
        "x": x,
        "y": y,
        "frameless": True,       # no window frame / title bar
        "transparent": True,     # aura floats on the desktop
        "on_top": True,          # always-on-top overlay
        "easy_drag": False,      # bridge handles drag vs click-to-expand
        "resizable": False,
        "shadow": False,
        "background_color": KEY_COLOR_HEX,  # color-keyed to transparent
    }



# --------------------------------------------------------------------------
# Win32 color-key transparency (the actual aura-on-desktop mechanism)
# --------------------------------------------------------------------------
# pywebview transparent=True does NOT work on Windows/WebView2. Instead:
# page background = exact #000, window = WS_EX_LAYERED + LWA_COLORKEY on
# black => background pixels vanish, aura particles/glow remain, clicks
# pass through the vanished pixels. Drag/click still work on the aura.
KEY_COLOR_HEX = "#000000"
KEY_COLORREF = 0x00000000  # COLORREF 0x00BBGGRR for pure black
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
LWA_COLORKEY = 0x00000001
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020


def _win32_user32(user32=None):
    if user32 is not None:
        return user32
    if os.name != "nt":
        return None
    try:
        import ctypes

        return ctypes.windll.user32  # type: ignore[attr-defined]
    except Exception:
        return None


def enable_dpi_awareness(user32=None, shcore=None) -> bool:
    """Per-monitor DPI awareness so mini-orb size/position are physical px
    and WebView2 does not render a small page inside a big white window."""
    if os.name != "nt" and user32 is None and shcore is None:
        return False
    try:
        u = _win32_user32(user32)
        if u is not None and hasattr(u, "SetProcessDpiAwarenessContext"):
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
            if u.SetProcessDpiAwarenessContext(-4):
                return True
        if shcore is None and os.name == "nt":
            import ctypes

            shcore = ctypes.windll.shcore  # type: ignore[attr-defined]
        if shcore is not None and hasattr(shcore, "SetProcessDpiAwareness"):
            return shcore.SetProcessDpiAwareness(2) == 0  # per-monitor
    except Exception as exc:
        log(f"dpi awareness failed (continuing): {exc}")
    return False


def find_window_hwnd(window=None, user32=None) -> int | None:
    """HWND from pywebview native handle, else FindWindowW by title."""
    native = getattr(window, "native", None)
    handle = getattr(native, "Handle", None) if native is not None else None
    if handle:
        try:
            return int(handle)
        except Exception:
            pass
    u = _win32_user32(user32)
    if u is not None and hasattr(u, "FindWindowW"):
        try:
            hwnd = u.FindWindowW(None, "JET")
            return int(hwnd) if hwnd else None
        except Exception:
            return None
    return None


def _apply_key_to_hwnd(hwnd: int, u) -> bool:
    get_long = getattr(u, "GetWindowLongPtrW", None) or u.GetWindowLongW
    set_long = getattr(u, "SetWindowLongPtrW", None) or u.SetWindowLongW
    ex = int(get_long(hwnd, GWL_EXSTYLE))
    set_long(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED | WS_EX_TOPMOST)
    ok = u.SetLayeredWindowAttributes(hwnd, KEY_COLORREF, 255, LWA_COLORKEY)
    if hasattr(u, "SetWindowPos"):
        u.SetWindowPos(hwnd, -1, 0, 0, 0, 0,  # HWND_TOPMOST
                       SWP_NOSIZE | SWP_NOMOVE | SWP_FRAMECHANGED)
    return bool(ok)


def apply_color_key_transparency(window=None, hwnd=None, user32=None,
                                 enum_children=True) -> bool:
    """Make #000 pixels of the JET window see-through (layered color key).

    Applies to the top-level window and its child HWNDs (WebView2 renders
    in a child window; keying only the parent can leave the black square).
    Returns True if the top-level key was set. Never raises; logs honestly.
    """
    u = _win32_user32(user32)
    if u is None:
        log("color-key transparency: not Windows / no user32, skipped")
        return False
    hwnd = hwnd or find_window_hwnd(window, user32=u)
    if not hwnd:
        log("color-key transparency: JET window HWND not found yet")
        return False
    try:
        ok = _apply_key_to_hwnd(int(hwnd), u)
        children = 0
        if enum_children and hasattr(u, "EnumChildWindows"):
            try:
                import ctypes

                found: list[int] = []

                def _collect(child, _lparam):
                    if child:
                        found.append(int(child))
                    return True

                # EnumChildWindows already recurses into ALL descendants
                # (WebView2 nests several HWNDs deep); key every one.
                try:
                    cb = ctypes.WINFUNCTYPE(
                        ctypes.c_bool, ctypes.c_void_p,
                        ctypes.c_void_p)(_collect)
                except Exception:  # non-Windows test doubles take a callable
                    cb = _collect
                u.EnumChildWindows(int(hwnd), cb, 0)
                for child in found:
                    try:
                        if _apply_key_to_hwnd(child, u):
                            children += 1
                    except Exception:
                        pass
            except Exception as exc:
                log(f"color-key child windows skipped: {exc}")
        log(f"color-key transparency applied hwnd={hwnd} ok={ok} "
            f"children={children}")
        return ok
    except Exception as exc:
        log(f"color-key transparency failed: {exc}")
        return False


# --------------------------------------------------------------------------
# Layer 1: WebView2 DefaultBackgroundColor alpha=0 (pythonnet / clr)
# --------------------------------------------------------------------------
# pywebview's edgechromium backend is a WinForms form hosting a WebView2
# control (pythonnet). That control has DefaultBackgroundColor; setting it
# to Color.FromArgb(0,0,0,0) stops WebView2 painting its opaque default
# (white/black) behind the page. Combined with the color-key layer below,
# only the aura remains. Everything guarded: any failure just logs.

def _transparent_color(color_factory=None):
    """System.Drawing.Color with alpha 0, via clr; injectable for tests."""
    if color_factory is not None:
        return color_factory(0, 0, 0, 0)
    import clr  # pythonnet, ships with pywebview on Windows
    clr.AddReference("System.Drawing")
    from System.Drawing import Color  # type: ignore
    return Color.FromArgb(0, 0, 0, 0)


def _iter_native_controls(root, max_nodes=200):
    """Breadth-first walk of a WinForms control tree (Controls collections)."""
    seen, queue, out = set(), [root], []
    while queue and len(out) < max_nodes:
        node = queue.pop(0)
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        out.append(node)
        controls = getattr(node, "Controls", None)
        if controls is None:
            continue
        try:
            queue.extend(list(controls))
        except Exception:
            try:  # .NET collection: Count + indexer
                queue.extend(controls[i] for i in range(int(controls.Count)))
            except Exception:
                pass
    return out


def set_webview2_transparent_background(window=None, color_factory=None,
                                        native=None) -> bool:
    """Set DefaultBackgroundColor=transparent on every WebView2 control in
    the native window tree. Returns True if at least one was set. Logs each
    outcome to jet_app.log; never raises."""
    root = native if native is not None else getattr(window, "native", None)
    if root is None:
        log("webview2-alpha: no native window yet, skipped")
        return False
    try:
        color = _transparent_color(color_factory)
    except Exception as exc:
        log(f"webview2-alpha: clr/System.Drawing unavailable: {exc}")
        return False
    set_count = 0
    for node in _iter_native_controls(root):
        if hasattr(node, "DefaultBackgroundColor"):
            try:
                node.DefaultBackgroundColor = color
                set_count += 1
                log(f"webview2-alpha: DefaultBackgroundColor=alpha0 set on "
                    f"{type(node).__name__}")
            except Exception as exc:
                log(f"webview2-alpha: set failed on "
                    f"{type(node).__name__}: {exc}")
    if not set_count:
        log("webview2-alpha: no DefaultBackgroundColor control found yet "
            "(WebView2 child may appear after load; will retry)")
    return set_count > 0


# --------------------------------------------------------------------------
# Fallback: circular shaped window (SetWindowRgn ellipse)
# --------------------------------------------------------------------------
# If both alpha layers fail on some machine, at least the window itself is
# a circle — aura only, no square corners. JET_AURA_CIRCLE=1 forces it;
# DesktopApp also auto-applies it when the color-key reports failure.

def ellipse_region_bounds(width: int, height: int) -> tuple[int, int, int, int]:
    """CreateEllipticRgn bounds; +1 because right/bottom are exclusive."""
    return (0, 0, max(2, int(width)) + 1, max(2, int(height)) + 1)


def circle_fallback_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get("JET_AURA_CIRCLE", "")).strip() in ("1", "true", "yes")


def apply_circle_region(window=None, hwnd=None, user32=None,
                        width=None, height=None) -> bool:
    """Clip the JET window to an ellipse (aura circle). Never raises."""
    u = _win32_user32(user32)
    if u is None or not hasattr(u, "CreateEllipticRgn") \
            or not hasattr(u, "SetWindowRgn"):
        log("circle-region: not Windows / no region API, skipped")
        return False
    hwnd = hwnd or find_window_hwnd(window, user32=u)
    if not hwnd:
        log("circle-region: JET window HWND not found yet")
        return False
    w = width or getattr(window, "width", None) or EXPANDED_W
    h = height or getattr(window, "height", None) or EXPANDED_H
    try:
        rgn = u.CreateEllipticRgn(*ellipse_region_bounds(int(w), int(h)))
        if not rgn:
            log("circle-region: CreateEllipticRgn returned null")
            return False
        # System owns the region after a successful SetWindowRgn.
        ok = u.SetWindowRgn(int(hwnd), rgn, True)
        log(f"circle-region applied hwnd={hwnd} size={w}x{h} ok={bool(ok)}")
        return bool(ok)
    except Exception as exc:
        log(f"circle-region failed: {exc}")
        return False

# --------------------------------------------------------------------------
# JS API (called from static/app-bridge.js as window.pywebview.api.*)
# --------------------------------------------------------------------------

class JetApi:
    def __init__(self, app: "DesktopApp"):
        self._app = app

    def expand(self):
        self._app.set_mode(mini=False)
        return {"mode": "expanded"}

    def shrink(self):
        self._app.set_mode(mini=True)
        return {"mode": "mini"}

    def toggle(self):
        self._app.set_mode(mini=not self._app.mini)
        return {"mode": "mini" if self._app.mini else "expanded"}

    def move_by(self, dx, dy):
        self._app.move_by(int(dx), int(dy))
        return {"ok": True}

    def transparency_check(self):
        self._app.apply_transparency()
        return dict(self._app.transparency_status)

    def quit(self):
        self._app.quit()
        return {"ok": True}


class DesktopApp:
    def __init__(self, webview_module=None):
        self.webview = webview_module
        self.window = None
        self.mini = False
        self.backend_proc = None
        self.backend_adopted = False
        self.tray = None
        self.state = load_state()
        self.transparency_status: dict = {}
        self.screen_w, self.screen_h = screen_size()
        self.api = JetApi(self)

    # -- window mode -----------------------------------------------------
    def set_mode(self, mini: bool) -> None:
        self.mini = bool(mini)
        win = self.window
        if win is None:
            return
        try:
            if self.mini:
                x, y = mini_position(self.screen_w, self.screen_h, self.state)
                win.resize(MINI_W, MINI_H)
                win.move(x, y)
            else:
                x, y = expanded_position(self.screen_w, self.screen_h)
                win.resize(EXPANDED_W, EXPANDED_H)
                win.move(x, y)
            win.evaluate_js(
                "window.__JET_APP_SET_MODE__ && "
                f"window.__JET_APP_SET_MODE__('{'mini' if self.mini else 'expanded'}')")
            # Resize can drop layered attributes / repaint white; re-key.
            self.apply_transparency()
        except Exception as exc:  # window may be closing
            log(f"set_mode failed: {exc}")

    def apply_transparency(self) -> bool:
        """All transparency layers, each logged to jet_app.log:
        1) WebView2 DefaultBackgroundColor alpha=0, 2) Win32 color-key on
        window + all descendant HWNDs, 3) ellipse region if forced via
        JET_AURA_CIRCLE=1 or if the color-key failed (no square corners)."""
        w, h = (MINI_W, MINI_H) if self.mini else (EXPANDED_W, EXPANDED_H)
        alpha_ok = set_webview2_transparent_background(window=self.window)
        key_ok = apply_color_key_transparency(window=self.window)
        circle_ok = None
        if circle_fallback_enabled() or not key_ok:
            circle_ok = apply_circle_region(window=self.window,
                                            width=w, height=h)
        self.transparency_status = {
            "webview2_alpha": alpha_ok, "color_key": key_ok,
            "circle_region": circle_ok, "mode": "mini" if self.mini
            else "expanded"}
        log(f"transparency check: {self.transparency_status}")
        return bool(alpha_ok or key_ok or circle_ok)

    def schedule_transparency_reapply(self, delays=(0, 0.25, 0.5, 1, 2, 3,
                                                    5, 7, 10),
                                      sleep_fn=None, thread_factory=None):
        """Reapply layers periodically for the first ~10s: the WebView2
        child HWND/control appears late and can repaint opaque."""
        sleep_fn = sleep_fn or time.sleep

        def _run():
            elapsed = 0.0
            for delay in delays:
                if delay > elapsed:
                    sleep_fn(delay - elapsed)
                    elapsed = delay
                try:
                    self.apply_transparency()
                except Exception as exc:
                    log(f"transparency reapply failed: {exc}")

        factory = thread_factory or (
            lambda target: threading.Thread(target=target, daemon=True,
                                            name="jet-transparency"))
        thread = factory(_run)
        thread.start()
        return thread

    def move_by(self, dx: int, dy: int) -> None:
        win = self.window
        if win is None:
            return
        try:
            x = int(getattr(win, "x", 0) or 0) + dx
            y = int(getattr(win, "y", 0) or 0) + dy
            win.move(x, y)
            if self.mini:
                self.state["mini_x"], self.state["mini_y"] = x, y
                save_state(self.state)
        except Exception as exc:
            log(f"move_by failed: {exc}")

    def quit(self) -> None:
        try:
            if self.window is not None:
                self.window.destroy()
        except Exception:
            pass
        self.shutdown()

    def shutdown(self) -> None:
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
            self.tray = None
        if not self.backend_adopted:
            kill_process_tree(self.backend_proc)
        self.backend_proc = None

    # -- tray (optional, guarded) ----------------------------------------
    def start_tray(self) -> bool:
        try:
            import pystray
            from PIL import Image, ImageDraw
        except Exception as exc:
            log(f"tray unavailable (optional): {exc}")
            return False
        try:
            icon_path = BASE_DIR / "src-tauri" / "icons" / "icon.png"
            if icon_path.exists():
                image = Image.open(icon_path)
            else:
                image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
                d = ImageDraw.Draw(image)
                d.ellipse([8, 8, 56, 56], fill=(245, 158, 11, 255))
                d.ellipse([22, 22, 42, 42], fill=(251, 191, 36, 255))
            menu = pystray.Menu(
                pystray.MenuItem("Expand orb",
                                 lambda *_: self.set_mode(mini=False),
                                 default=True),
                pystray.MenuItem("Mini orb",
                                 lambda *_: self.set_mode(mini=True)),
                pystray.MenuItem("Transparency check",
                                 lambda *_: self.apply_transparency()),
                pystray.MenuItem("Quit JET", lambda *_: self.quit()),
            )
            self.tray = pystray.Icon("JET", image, "JET", menu)
            threading.Thread(target=self.tray.run, daemon=True,
                             name="jet-tray").start()
            return True
        except Exception as exc:
            log(f"tray start failed (optional): {exc}")
            self.tray = None
            return False

    # -- main -------------------------------------------------------------
    def run(self) -> int:
        if self.webview is None:
            self.webview = import_webview()  # raises with install help
        self.backend_proc, self.backend_adopted = ensure_backend()
        kwargs = window_kwargs(self.screen_w, self.screen_h)
        kwargs["js_api"] = self.api
        enable_dpi_awareness()
        self.window = self.webview.create_window(**kwargs)
        try:
            self.window.events.closed += lambda: self.shutdown()
        except Exception:
            pass
        # Key out the black background as soon as the native window exists,
        # and re-key after load/resize (WebView2 child HWND appears late).
        for event_name in ("before_show", "shown", "loaded", "resized"):
            try:
                event = getattr(self.window.events, event_name)
                event += lambda *a, **k: self.apply_transparency()
            except Exception:
                pass
        self.start_tray()
        self.schedule_transparency_reapply()
        log("app window starting (frameless transparent aura)")
        try:
            # gui='edgechromium' = Edge WebView2 on Windows; pywebview picks
            # it by default there. Never fall back to a browser window.
            self.webview.start(gui="edgechromium" if os.name == "nt" else None,
                               debug=False)
        finally:
            self.shutdown()
        return 0


# --------------------------------------------------------------------------
# Missing-dependency handling (honest, no silent browser)
# --------------------------------------------------------------------------

INSTALL_HELP = (
    "JET app needs pywebview (Edge WebView2 window) and it is not installed "
    "or WebView2 is missing.\n\n"
    "Fix (one time):\n"
    "  1. Double-click install_jet_app.bat in the JET folder, OR run:\n"
    "       .venv\\Scripts\\python.exe -m pip install pywebview pystray Pillow\n"
    "  2. If WebView2 itself is missing, install the free Microsoft Edge "
    "WebView2 Runtime from microsoft.com/edge (usually already on Windows "
    "10/11).\n"
    "  3. Launch JET again from the JET shortcut.\n\n"
    "JET will not open a browser instead unless you explicitly run:\n"
    "  desktop_app.py --browser-fallback"
)


def import_webview():
    try:
        import webview  # pywebview

        return webview
    except Exception as exc:
        raise RuntimeError(f"{INSTALL_HELP}\n\nImport error: {exc}") from exc


def show_message(text: str) -> None:
    log(text)
    print(text, file=sys.stderr)
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(  # type: ignore[attr-defined]
                None, text, "JET", 0x10)  # MB_ICONERROR
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="JET desktop app (aura only)")
    parser.add_argument("--browser-fallback", action="store_true",
                        help="explicitly open the UI in a browser if the "
                             "app window cannot start (never automatic)")
    args = parser.parse_args(argv)

    lock = SingleInstance()
    if not lock.acquire():
        log("another JET app instance is already running; exiting")
        return 0
    try:
        app = DesktopApp()
        try:
            return app.run()
        except RuntimeError as exc:
            show_message(str(exc))
            if args.browser_fallback:
                import webbrowser

                ensure_backend()
                webbrowser.open(APP_URL)
                return 0
            return 1
    finally:
        lock.release()


if __name__ == "__main__":
    raise SystemExit(main())
