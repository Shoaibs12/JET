"""Brick 4 (Tauri shell) structural tests — stdlib only, no Rust toolchain.

The shell is implemented on Linux without cargo/rustc, so this suite
validates everything that can be validated without compiling:
  * tauri.conf.json / package.json / capabilities JSON structure and values
  * Cargo.toml (tomllib) dependencies and tray feature
  * sidecar command construction, mirrored from src-tauri/src/sidecar.rs
  * window geometry math, mirrored from src-tauri/src/window_state.rs
  * key Rust/JS source invariants (hotkey, tray ids, taskkill /T, ...)
  * bridge JS presence in index.html, icons on disk, no secrets, docs

Run: python test_brick4.py   (exit 0 = PASS)
"""

from __future__ import annotations

import json
import re
import struct
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FAILURES: list[str] = []
CHECKS = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"{'PASS' if cond else 'FAIL'}  {name}  {detail}")
    if not cond:
        FAILURES.append(name)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Mirrored logic from src-tauri/src/sidecar.rs (keep in sync!)
# ---------------------------------------------------------------------------

MAX_RESTARTS = 3
THREAD_CAPS = [
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS",
    "NUMEXPR_NUM_THREADS", "TORCH_NUM_THREADS", "CT2_NUM_THREADS",
    "ORT_INTRA_OP_NUM_THREADS", "ORT_INTER_OP_NUM_THREADS",
]


def python_candidates(root: str, windows: bool):
    if windows:
        return [
            (f"{root}\\.venv\\Scripts\\python.exe", []),
            ("py", ["-3.12"]),
            ("py", ["-3"]),
            ("python", []),
        ]
    return [(f"{root}/.venv/bin/python", []), ("python3", []), ("python", [])]


def resolve_python(root: str, windows: bool, exists):
    for program, prefix in python_candidates(root, windows):
        is_bare = "/" not in program and "\\" not in program
        if is_bare or exists(program):
            return program, list(prefix)
    return python_candidates(root, windows)[-1]


def build_sidecar_command(root: str, windows: bool, exists):
    program, args = resolve_python(root, windows, exists)
    args = args + ["server.py"]
    env = {k: "4" for k in THREAD_CAPS}
    env["PYTHONUNBUFFERED"] = "1"
    env["JET_SHELL"] = "tauri"
    return {"program": program, "args": args, "cwd": root, "env": env}


def restart_delay(index: int):
    return None if index >= MAX_RESTARTS else float(1 << index)


# Mirrored from src-tauri/src/window_state.rs
MINI_W = MINI_H = 184.0
EDGE_MARGIN = 24.0
TASKBAR_ALLOWANCE = 72.0


def bottom_right(monitor, width, height):
    mx, my, mw, mh = monitor
    return (mx + mw - width - EDGE_MARGIN, my + mh - height - TASKBAR_ALLOWANCE)


def clamp_to_monitor(pos, size, monitor):
    mx, my, mw, mh = monitor
    return (
        min(max(pos[0], mx), max(mx + mw - size[0], mx)),
        min(max(pos[1], my), max(my + mh - size[1], my)),
    )


# ---------------------------------------------------------------------------
# Config structure
# ---------------------------------------------------------------------------

conf = json.loads(read("src-tauri/tauri.conf.json"))
check("conf productName", conf.get("productName") == "JET")
check("conf identifier", conf.get("identifier") == "com.jet.assistant")
check(
    "frontendDist is ../static (never ../, which would embed .env)",
    conf.get("build", {}).get("frontendDist") == "../static",
)
check("withGlobalTauri for bridge invoke", conf.get("app", {}).get("withGlobalTauri") is True)

windows = conf.get("app", {}).get("windows", [])
check("exactly one window", len(windows) == 1)
win = windows[0] if windows else {}
check("window label main", win.get("label") == "main")
check("window frameless", win.get("decorations") is False)
check("window transparent (mini-orb)", win.get("transparent") is True)
check("window starts hidden until backend healthy", win.get("visible") is False)
check("expanded size 1280x800", (win.get("width"), win.get("height")) == (1280, 800))
check("expanded min size sane", win.get("minWidth", 0) >= 900 and win.get("minHeight", 0) >= 560)
check(
    "WebView2 autoplay allowed for greeting TTS",
    "autoplay-policy=no-user-gesture-required" in win.get("additionalBrowserArgs", ""),
)
csp = conf.get("app", {}).get("security", {}).get("csp", "")
check("CSP allows loopback UI + websocket", "http://127.0.0.1:8765" in csp and "ws://127.0.0.1:8765" in csp)
check("CSP allows Tauri IPC", "ipc:" in csp and "ipc.localhost" in csp)

bundle_icons = conf.get("bundle", {}).get("icon", [])
check("bundle icons listed", len(bundle_icons) >= 4, str(bundle_icons))
for rel in bundle_icons:
    check(f"icon exists {rel}", (ROOT / "src-tauri" / rel).is_file())

pkg = json.loads(read("package.json"))
scripts = pkg.get("scripts", {})
check("package.json tauri scripts", scripts.get("tauri:dev") == "tauri dev" and scripts.get("tauri:build") == "tauri build")
check("tauri CLI devDependency", "@tauri-apps/cli" in pkg.get("devDependencies", {}))

cap = json.loads(read("src-tauri/capabilities/default.json"))
check("capability scoped to main window", cap.get("windows") == ["main"])
check(
    "capability remote origin is exact loopback backend",
    cap.get("remote", {}).get("urls") == ["http://127.0.0.1:8765/*"],
)
perms = cap.get("permissions", [])
check("capability allows event listen", "core:event:allow-listen" in perms)
check("capability allows start-dragging", "core:window:allow-start-dragging" in perms)
check(
    "capability grants no fs/shell/http to JS",
    not any(p.startswith(("fs:", "shell:", "http:")) for p in perms),
    str(perms),
)

cargo = tomllib.loads(read("src-tauri/Cargo.toml"))
deps = cargo.get("dependencies", {})
check("cargo tauri 2 + tray-icon", deps.get("tauri", {}).get("version") == "2" and "tray-icon" in deps.get("tauri", {}).get("features", []))
for plugin in ("tauri-plugin-single-instance", "tauri-plugin-autostart", "tauri-plugin-global-shortcut"):
    check(f"cargo {plugin} v2", deps.get(plugin) == "2")
check("cargo lib name jet_lib", cargo.get("lib", {}).get("name") == "jet_lib")
check("build.rs present", "tauri_build::build()" in read("src-tauri/build.rs"))
check("main.rs calls jet_lib::run", "jet_lib::run()" in read("src-tauri/src/main.rs"))

# ---------------------------------------------------------------------------
# Mirrored sidecar logic
# ---------------------------------------------------------------------------

cmd = build_sidecar_command(r"D:\JET", True, lambda p: True)
check("windows prefers .venv python", cmd["program"] == r"D:\JET\.venv\Scripts\python.exe" and cmd["args"] == ["server.py"])
cmd = build_sidecar_command(r"D:\JET", True, lambda p: False)
check("windows falls back to py -3.12", cmd["program"] == "py" and cmd["args"] == ["-3.12", "server.py"])
cmd = build_sidecar_command("/home/ted/JET", False, lambda p: True)
check("unix prefers .venv python", cmd["program"] == "/home/ted/JET/.venv/bin/python")
cmd = build_sidecar_command("/home/ted/JET", False, lambda p: False)
check("unix falls back to python3", cmd["program"] == "python3")
check("thread caps all 4", all(cmd["env"][k] == "4" for k in THREAD_CAPS))
check("cwd is checkout root", cmd["cwd"] == "/home/ted/JET")
check("restart backoff 1/2/4 then give up", [restart_delay(i) for i in range(4)] == [1.0, 2.0, 4.0, None])

# Mirrored window geometry
x, y = bottom_right((0.0, 0.0, 1920.0, 1080.0), MINI_W, MINI_H)
check("mini default bottom-right clears taskbar", (x, y) == (1712.0, 824.0), f"{x},{y}")
x, y = clamp_to_monitor((5000.0, -300.0), (MINI_W, MINI_H), (0.0, 0.0, 1920.0, 1080.0))
check("clamp pulls offscreen mini back", (x, y) == (1920.0 - MINI_W, 0.0))

# ---------------------------------------------------------------------------
# Rust source invariants
# ---------------------------------------------------------------------------

lib = read("src-tauri/src/lib.rs")
sidecar = read("src-tauri/src/sidecar.rs")
backend = read("src-tauri/src/backend.rs")
wstate = read("src-tauri/src/window_state.rs")

check("backend loopback 8765", 'BACKEND_HOST: &str = "127.0.0.1"' in sidecar and "BACKEND_PORT: u16 = 8765" in sidecar)
check("MAX_RESTARTS = 3", "MAX_RESTARTS: u32 = 3" in sidecar)
check("venv python candidate (windows)", r".venv" in sidecar and "Scripts" in sidecar and "python.exe" in sidecar)
check("py launcher fallback", '"-3.12"' in sidecar)
check("JET_HOME discovery", "JET_HOME" in lib and r"D:\JET" in sidecar)
check("process-tree kill taskkill /T /F", '"taskkill"' in sidecar and '"/T"' in sidecar and '"/F"' in sidecar)
check("no console window spawn", "CREATE_NO_WINDOW" in sidecar and "0x0800_0000" in sidecar)
check("health endpoint polled", '"/health"' in backend)
check("mute endpoint posted", '"/api/handsfree/mute"' in backend)
check("wake modes expand", all(m in backend for m in ("wait_command", "recording", "processing", "barge_in")))
check("quiet/mute status fields", "quiet_paused" in backend and "greeting" in backend)

check(
    "single-instance plugin registered first",
    lib.index(".plugin(tauri_plugin_single_instance") < lib.index(".plugin(tauri_plugin_autostart"),
)
check("autostart plugin", "tauri_plugin_autostart::init" in lib and "autolaunch()" in lib)
check("Ctrl+Alt+J hotkey", "Modifiers::CONTROL | Modifiers::ALT" in lib and "Code::KeyJ" in lib)
for tray_id in ('"open"', '"mute"', '"settings"', '"diagnostics"', '"autostart"', '"quit"'):
    check(f"tray item {tray_id}", tray_id in lib)
check("tray left-click toggles", "MouseButton::Left" in lib and "toggle_window" in lib)
check("mini always-on-top + skip taskbar", "set_always_on_top(true)" in lib and "set_skip_taskbar(true)" in lib)
check("expanded not always-on-top", "set_always_on_top(false)" in lib)
check("close shrinks instead of quitting", "prevent_close" in lib)
check("navigate to backend UI", "window.navigate" in lib and "BACKEND_URL" in lib)
check("adopt running backend", "adopted" in lib and "already running" in lib)
check("window state persisted", "window-state.json" in wstate and "app_data_dir" in lib)
for cmd_name in ("jet_bridge_ready", "jet_expand", "jet_collapse", "jet_toggle",
                 "jet_orb_state", "jet_user_activity", "jet_greeting_done",
                 "jet_autostart_status", "jet_autostart_set"):
    check(f"command {cmd_name}", f"fn {cmd_name}" in lib and cmd_name in lib.split("generate_handler!")[1].split("]")[0])
check("rust unit tests present", lib.count("#[cfg(test)]") + sidecar.count("#[cfg(test)]") + backend.count("#[cfg(test)]") + wstate.count("#[cfg(test)]") >= 3)

# ---------------------------------------------------------------------------
# Bridge JS + index.html (tiny additive edit only)
# ---------------------------------------------------------------------------

index = read("static/index.html")
check("bridge script included once", index.count("tauri-bridge.js") == 1)
check(
    "bridge loads after app.js",
    index.index("/static/app.js") < index.index("/static/tauri-bridge.js"),
)
bridge = read("static/tauri-bridge.js")
check("bridge no-ops in plain browser", "window.__TAURI__" in bridge and "return;" in bridge)
check("bridge mini class + transparent", "jet-mini" in bridge and "transparent" in bridge)
check("bridge reduced particles event", "jet:mini-mode" in bridge and "particleScale" in bridge and "targetParticles" in bridge)
check("bridge drag vs click", "startDragging" in bridge and "jet_expand" in bridge)
check("bridge mute/quiet badge", "MIC MUTED" in bridge and "QUIET HOURS" in bridge)
check("bridge settings/diagnostics actions", "toggle-settings-btn" in bridge and "/api/diagnostics" in bridge)
check("bridge greeting + orb state reporting", "jet_greeting_done" in bridge and "jet_orb_state" in bridge)
check("bridge autostart toggle in settings", "jet-autostart-toggle" in bridge and "jet_autostart_set" in bridge)
check("bridge confirm prompt force-expands", "confirm-banner" in bridge)

# ---------------------------------------------------------------------------
# Icons are real PNGs with expected dimensions
# ---------------------------------------------------------------------------

def png_size(path: Path):
    data = path.read_bytes()[:24]
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG"
    return struct.unpack(">II", data[16:24])


for rel, size in (("32x32.png", 32), ("128x128.png", 128), ("128x128@2x.png", 256), ("icon.png", 512)):
    check(f"icon {rel} is {size}x{size} PNG", png_size(ROOT / "src-tauri/icons" / rel) == (size, size))
ico = (ROOT / "src-tauri/icons/icon.ico").read_bytes()
check("icon.ico header", ico[:4] == b"\x00\x00\x01\x00")

# ---------------------------------------------------------------------------
# Docs, gitignore, secrets
# ---------------------------------------------------------------------------

docs = read("docs/BRICK4-TAURI.md")
for needle in ("npm run tauri:dev", "npm run tauri:build", "JET_HOME", "Ctrl+Alt+J",
               "remove_autostart.bat", "Manual verification checklist", "not"):
    check(f"docs mention {needle!r}", needle in docs)
gitignore = read(".gitignore")
check("gitignore covers node_modules + target", "node_modules/" in gitignore and "src-tauri/target/" in gitignore)
check("gitignore still covers .env", ".env" in gitignore)

new_files = [
    "package.json", "docs/BRICK4-TAURI.md", "static/tauri-bridge.js",
    "src-tauri/Cargo.toml", "src-tauri/tauri.conf.json",
    "src-tauri/capabilities/default.json", "src-tauri/src/lib.rs",
    "src-tauri/src/sidecar.rs", "src-tauri/src/backend.rs",
    "src-tauri/src/window_state.rs", "src-tauri/src/main.rs",
]
secret_re = re.compile(r"(gsk_[A-Za-z0-9]{20,}|AIza[A-Za-z0-9_-]{20,}|sk-or-[A-Za-z0-9-]{20,})")
for rel in new_files:
    check(f"no secrets in {rel}", not secret_re.search(read(rel)))

print(f"\n{CHECKS} checks, {len(FAILURES)} failures")
print(f"\n{'BRICK4:0 PASS' if not FAILURES else 'BRICK4:1 FAIL ' + str(FAILURES)}")
sys.exit(1 if FAILURES else 0)
