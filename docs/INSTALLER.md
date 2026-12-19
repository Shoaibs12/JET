# JET Installer (Brick 7)

Status: **configuration + sidecar setup scripts ready; no installer has been
built or verified on Windows yet.** The Tauri shell is owned by Brick 4
(`src-tauri/`); this document and `installer/tauri-bundle-override.json` are
the hand-off contract for it. Nothing here creates `src-tauri/`.

## Shape

```
JET.exe (Tauri shell, Brick 4)
  └─ spawns Python sidecar on 127.0.0.1:8765 (FastAPI, server.py)
       ├─ static/ UI (orb + /setup wizard)
       ├─ .env            provider keys, local only, never bundled with values
       ├─ config.json     user settings
       ├─ jet.db          SQLite memory
       └─ models/         Vosk wake model + speaker ONNX (large, not in git)
```

Target machine: Windows 10/11 64-bit, Ryzen 5 5500U class, **8 GB RAM**.
Idle budget UI+backend < ~600 MB; thread caps stay at 4 (`core/config.py`).
The installer must stay per-user (`currentUser` NSIS) so no admin prompt is
needed and autostart/data live under the user's profile.

## Tauri bundle override

`installer/tauri-bundle-override.json` is a merge fragment for
`src-tauri/tauri.conf.json` (deep-merge the `bundle` object; do not replace
Brick 4's app/window config). It declares:

- `targets: ["nsis"]` — single Windows installer.
- `externalBin: ["binaries/jet-backend"]` — the Python sidecar. Tauri expects
  the target-triple-suffixed file at build time, e.g.
  `src-tauri/binaries/jet-backend-x86_64-pc-windows-msvc.exe`.
- `resources` — `static/` UI plus the sidecar setup scripts.
- `webviewInstallMode: downloadBootstrapper` — WebView2 runtime fetched on
  first install if missing (keeps the installer small on 8 GB machines).
- NSIS `installMode: currentUser`, English, Start Menu folder `JET`.

Icons referenced (`icons/*.png`, `icons/icon.ico`) must be supplied by the
Tauri brick; they do not exist yet.

## Python sidecar: two supported routes

1. **Dev/source route (works today):** `installer\install.bat`
   (or `installer\install.ps1 -WithOcr -WithUia`) finds Python 3.12+,
   creates `.venv`, installs `requirements.txt`, seeds `.env` from
   `.env.example` only if missing, and creates `models/` folders.
   It never overwrites an existing `.env`, `config.json`, or `jet.db`.
2. **Packaged route (not built/verified):** freeze `server.py` into
   `jet-backend-x86_64-pc-windows-msvc.exe` (e.g. PyInstaller) and place it
   under `src-tauri/binaries/` for `externalBin`. Heavy/lazy deps
   (faster-whisper, vosk, sherpa-onnx, sounddevice) must be smoke-tested in
   the frozen build; model files stay external under `models/`, never
   embedded, so updates don't re-ship ~70 MB of weights.

## First run

1. Start JET; backend binds `127.0.0.1:8765` only.
2. Open `http://127.0.0.1:8765/setup` (first-run wizard, `static/setup.html`):
   provider keys → written only to local `.env`, never echoed back;
   location (weather); provider **Test** buttons; link to owner-voice
   enrollment in the main UI.
3. Setup endpoints (`GET /api/setup/status`, `POST /api/setup`) reject
   non-localhost callers with 403.

## Optional extras (honest degradation without them)

| Feature | Needs | Without it |
| --- | --- | --- |
| `read_screen` OCR | Tesseract binary on PATH + `pip install pytesseract` (`-WithOcr`) | Tool reports OCR unavailable; no image leaves the PC |
| `describe_screen` vision | `screen.vision_model` in `config.json` + Groq key | Local OCR summary, labelled as such |
| UIA find/invoke/set-value | `pip install pywinauto` (`-WithUia`) | Helpers report unavailable; tab switching still tries comtypes/Ctrl+Tab |
| Wake word | `models/vosk-model-small-en-us-0.15` | Hands-free reports model missing |
| Owner voice gate | `models/speaker/3dspeaker_...onnx` + enrollment | Gate reports not enrolled |

Screen privacy: capture/OCR are local; describing may send the screenshot to
the configured Groq vision model only after confirmation. Images never go to
Gemini/OpenRouter unless the user explicitly sets
`screen.allow_image_providers`. Password/banking/OTP-looking screens are
blocked pending a second, specific confirmation.

Example opt-in vision config (model name is the user's choice; verify it
exists on their Groq account and mind the 100 req/day free-tier cap):

```json
{ "screen": { "vision_model": "<groq-vision-model-id>", "allow_image_providers": ["groq"] } }
```

## Data, updates, uninstall

- User data (`.env`, `config.json`, `jet.db`, `models/`) must survive
  updates and uninstall. NSIS current-user installs plus a data directory
  outside the install dir is the intended end state; today the backend reads
  these beside `server.py` (`core/config.py` `BASE_DIR`), so the packaged
  route needs a data-dir migration before first public build — flagged for
  Brick 4, not silently assumed here.
- Never bundle a real `.env`, `jet.db`, or keys. `.gitignore` already covers
  them; the bundler `resources` list above must stay that way.
- Code signing is not configured; unsigned NSIS builds will trigger
  SmartScreen. Decide on a certificate before distributing beyond the owner.
- Uninstall should remove the app + autostart entry and **keep** user data,
  offering deletion explicitly rather than doing it silently.

## Verification checklist (Windows, pending)

- [ ] Fresh VM/user: install, first-run wizard saves keys, provider tests pass
- [ ] Reinstall/upgrade keeps `.env`, `config.json`, `jet.db`, enrollment
- [ ] Idle RAM (shell + sidecar) < ~600 MB; orb FPS at Medium
- [ ] `read_screen` with/without Tesseract; sensitive-screen block
- [ ] `describe_screen` with vision model configured and without
- [ ] Uninstall leaves data; autostart removed
