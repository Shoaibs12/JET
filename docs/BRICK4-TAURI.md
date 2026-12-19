# Brick 4 — JET Tauri Desktop Shell

Tauri 2 shell around the existing JET backend and orb UI. The Python
FastAPI sidecar (`server.py`, `127.0.0.1:8765`) and `static/` UI are reused
unchanged, except one additive file: `static/tauri-bridge.js` (a no-op in a
plain browser) plus its `<script>` tag in `static/index.html`.

Target: Windows, Ryzen 5 5500U, 8 GB RAM. The shell is deliberately lean —
std threads + a std-only loopback HTTP client, no tokio/reqwest — so idle
cost is WebView2 plus a small Rust binary.

> **Status:** implemented on Linux without a Rust toolchain, so it has not
> been compiled yet. `test_brick4.py` validates config structure, mirrored
> sidecar/window logic, and JS syntax. First build + the manual checklist
> below happen on the laptop, sir.

## What it does

- **Sidecar lifecycle.** Finds the JET checkout (`JET_HOME` env var, then
  the exe folder and its ancestors, then cwd, then `D:\JET`), finds Python
  (`.venv\Scripts\python.exe` first, then `py -3.12`, `py -3`, `python`),
  starts `server.py` with thread caps at 4 and no console window, and polls
  `GET /health`. If a backend is already running (e.g. `run_jet.bat`), it is
  **adopted** and never killed by the shell; if it later disappears, the
  shell starts its own. Crashes restart at most **3 times** (1 s / 2 s / 4 s
  backoff, counter resets after 5 healthy minutes), then the tray tooltip
  and an in-UI banner report the failure instead of crash-looping.
  Quit kills the whole process tree (`taskkill /T /F`) — the `.venv`
  launcher stub spawns the real interpreter as a child (learning.md
  Lesson 3), so killing only the parent would orphan the server on 8765.
- **Boot flow.** Full orb window (1280×800, frameless, draggable by the
  "J.E.T." brand block) while the startup greeting speaks, then it shrinks
  to the mini-orb. If sir clicks/types during the greeting, it stays open.
  No greeting (already greeted this boot / disabled / quiet hours) shrinks
  after ~3 s. WebView2 is launched with
  `--autoplay-policy=no-user-gesture-required` so greeting TTS can play
  without a prior click.
- **Mini-orb.** 184×184, transparent, frameless, always-on-top, off the
  taskbar, bottom-right by default (clear of the taskbar). Drag to move —
  the position is remembered in
  `%APPDATA%\com.jet.assistant\window-state.json` (expanded size/position
  too). Click to expand. The bridge hides all panels, CSS-scales the orb,
  dispatches a `jet:mini-mode` event (`particleScale: 0.35`,
  `targetParticles: 600`) and calls `window.__JET_SET_ORB_DENSITY__("low")`
  if app.js ever exposes that hook — until then particle count is unchanged
  and only the render size shrinks.
- **Wake expand.** The shell polls `/health` every 700 ms; when hands-free
  mode enters `wait_command` / `recording` / `processing` / `barge_in` (or
  the conversation window is active) the mini-orb expands. It shrinks back
  after JET is idle for 25 s (covers the 20 s conversation window), unless
  sir interacted, which promotes it to manual. A confirmation prompt also
  force-expands via the bridge, so it can never hide in the mini-orb.
- **Tray.** Left-click toggles expand/shrink. Menu: **Open JET**,
  **Mute Mic** (check item, `POST /api/handsfree/mute`), **Settings**,
  **Diagnostics** (EDITH overlay via `GET /api/diagnostics`),
  **Start with Windows** (check item), **Quit JET**. Tooltip shows
  listening / muted / quiet-hours / backend-offline state. The mini-orb
  also shows a `MIC MUTED` / `QUIET HOURS` badge.
- **Hotkey.** `Ctrl+Alt+J` toggles expand/collapse globally. If another app
  owns it, registration failure is logged and everything else still works.
- **Single instance.** Launching JET again just expands the running orb.
- **Autostart.** `tauri-plugin-autostart` (tray toggle + a "Start JET with
  Windows" toggle injected into Settings). This replaces the `.bat`
  Startup shortcut — run `remove_autostart.bat` once so JET does not start
  twice (single-instance would absorb it, but clean is clean).
- **Close = shrink.** The frameless window has a "Mini orb" button; Alt+F4
  also shrinks instead of quitting. Real quit is tray → Quit JET.
- **Security.** Keys stay in the checkout's `.env`, read only by Python;
  the shell never reads them. `frontendDist` is `../static` only (never
  `../`, which would embed `.env`/`jet.db` into the binary). The webview
  capability (`src-tauri/capabilities/default.json`) is scoped to the exact
  loopback origin `http://127.0.0.1:8765/*` and grants only event
  listening + window dragging; JET's own commands are handled in Rust.
  No filesystem/shell access is exposed to JS.

## Prerequisites (laptop, one time)

1. Existing JET checkout working via `run_jet.bat` (`.venv` Python 3.12,
   `requirements.txt` installed, `.env` filled).
2. Rust stable (MSVC toolchain) — https://rustup.rs
3. Visual Studio Build Tools with the C++ workload (Tauri requirement).
4. Node.js LTS (for the Tauri CLI) — or `cargo install tauri-cli --version "^2"`
   and use `cargo tauri ...` instead of the npm scripts.
5. WebView2 runtime — preinstalled on Windows 11; the NSIS bundle also
   carries the download bootstrapper.

## Develop

```powershell
cd D:\JET
npm install
npm run tauri:dev
```

The shell starts the backend itself — do not run `run_jet.bat` first
(if you do, the shell adopts that backend and leaves it running on quit).
There is no `devUrl`: the window starts hidden on the bundled page and
navigates to `http://127.0.0.1:8765/` once `/health` answers, so static
file edits are served live by FastAPI on refresh.

## Build (portable exe)

```powershell
cd D:\JET
npm install
npm run tauri:build
```

Outputs:

- `src-tauri\target\release\jet.exe` — portable shell. Copy it into the
  repo root (`D:\JET\jet.exe`) so checkout discovery finds `server.py`
  next to it, or set `JET_HOME=D:\JET` if it lives elsewhere.
- `src-tauri\target\release\bundle\nsis\JET_0.4.0_x64-setup.exe` — NSIS
  installer for the shell. **Note:** Brick 4 does not bundle Python; the
  installed shell still needs the JET checkout (`.venv`, `.env`, `models/`)
  and finds it via `JET_HOME` or `D:\JET`. The self-contained installer is
  Brick 7.

Icons in `src-tauri/icons/` are generated from `orb_preview.png`
(center square crop). Regenerate any time with
`npm run tauri icon orb_preview.png` once the CLI is installed.

## Logs and state

- `%APPDATA%\com.jet.assistant\logs\shell.log` — shell decisions.
- `%APPDATA%\com.jet.assistant\logs\sidecar.log` — backend stdout/stderr.
- `%APPDATA%\com.jet.assistant\window-state.json` — mini-orb position and
  expanded geometry (logical pixels, clamped to the current monitor).

## Troubleshooting

- **Window never appears / "backend failed" tooltip:** check
  `sidecar.log`; usually `.venv` missing or port 8765 held by a stale
  `server.py` (the shell adopts a healthy one, but a hung one blocks the
  port — kill it in Task Manager). The window is shown after 25 s even if
  the backend is unhealthy, and the tray still works.
- **Checkout not found:** set `JET_HOME` to the repo folder, or put
  `jet.exe` in the repo root.
- **Ctrl+Alt+J does nothing:** another app registered it; see `shell.log`.
- **Greeting silent:** check system mute / quiet hours first; the backend
  also falls back to local playback if no UI connects in time.
- **Double start at boot:** run `remove_autostart.bat` (old shortcut) —
  autostart is owned by the Tauri plugin now.
- **Mini-orb on the wrong monitor after undocking:** position is clamped
  back on-screen automatically; drag it where you want it, sir.

## Manual verification checklist (laptop)

1. `npm run tauri:dev` compiles; window appears expanded, greeting speaks.
2. After the greeting, window shrinks to bottom-right mini-orb.
3. "Hey Jet, what time is it" — orb expands, answers, shrinks when idle.
4. Click mini-orb expands; drag moves it; restart — position remembered.
5. `Ctrl+Alt+J` toggles both ways from another app.
6. Tray: Open / Mute Mic (badge + wake pill agree) / Settings opens panel /
   Diagnostics overlay shows EDITH report / Quit leaves no `python.exe`
   holding 8765 (check Task Manager + `http://127.0.0.1:8765/health` dead).
7. Launch `jet.exe` twice — one instance, second launch expands the orb.
8. Kill the backend `python.exe` — shell restarts it (max 3); kill it 4
   times quickly — tray reports failure, no crash loop.
9. Start with Windows on → reboot → boot orb greeting → mini-orb;
   old `.bat` shortcut removed.
10. Quiet hours: mini-orb badge reads `QUIET HOURS`, wake does not expand.
11. Idle RAM: shell + WebView2 + backend within the ~600 MB budget
    (learning.md), orb FPS in the pill stays healthy in both modes.
