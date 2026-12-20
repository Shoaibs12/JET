# JET — Jarvis-style personal AI assistant

Local-first, voice-controlled Windows assistant with a quantum-core orb UI,
built for low-spec hardware (Ryzen 5 5500U, 8 GB RAM, integrated graphics).
JET addresses you as "sir" (configurable), answers live questions directly
(weather/news/search fetched server-side, never "go check this page"), and
only ever calls whitelisted tools with confirmation before dangerous actions.

Current state: **Bricks 1-7 code-complete + desktop aura app (Linux/mocked verification; Windows/Android live verification pending — see learning.md)** (see `learning.md` for the full,
honest build/test history — read it before changing anything).

## Run JET as an app (just the quantum aura) — start here

JET is a desktop app, not a web page. No browser opens and no localhost
page is ever shown: you see **only the quantum orb/aura** floating on your
desktop (Win32 layered-window color-key transparency — pywebview's
`transparent=True` does not work on Windows/WebView2, which briefly showed
a black square; fixed 20 Dec, pending Windows re-verification), frameless,
always on top — expanded for the greeting, then a 160px mini-orb
overlay bottom-right. Wake phrase or click expands it; drag moves it;
double-click shrinks it; tray icon has Expand / Mini orb / Quit.

```bat
git pull
install_jet_app.bat   :: one time: venv + deps + Desktop/Start Menu "JET" shortcut
:: then double-click the JET shortcut on your Desktop
```

Or without installing shortcuts: double-click `run_jet_app.bat`.
Optional autostart at Windows login: `install_autostart.bat`.
The Python backend still runs hidden internally on 127.0.0.1:8765 —
that is plumbing, never a page you open. App window = pywebview
(Edge WebView2, already on Windows 10/11); no Rust needed.
`run_jet.bat` + opening 127.0.0.1:8765 in a browser is **dev-only** now.

## Features

- **Hands-free voice**: always-on local wake phrases (Hey/Yo/Hi/Hello/Oho/Okay
  Jet, Jet wake up; bare "Jet" off by default) via Vosk grammar spotting,
  VAD endpointing, 20s follow-up window, push-to-talk fallback. Nothing
  streams to the cloud while waiting for a wake phrase.
- **Natural interruption (V3.1)**: speaking over JET stops its speech within
  ~300 ms and your utterance becomes the next command — no "Jet stop" needed
  (that still works). Echo/other-voice guards; toggle + sensitivity in
  Settings → Hands-Free.
- **Owner-voice only**: 5-phrase enrollment, local sherpa-onnx speaker
  embedding (audio never saved; convenience security, not banking-grade).
  Typed and push-to-talk input always bypass the gate.
- **One personality, three modes**: JARVIS (formal butler), FRIDAY (warmth
  and dry wit — the default flavour in casual chat, humour slider default
  55), EDITH (guardian/verifier + `run diagnostics`). Say "be serious" or
  "lighten up"; jokes never fire during errors, urgency, security, or
  confirmations.
- **Multi-provider brain**: local rules first (zero LLM cost), then
  Groq `gpt-oss-20b` → `gpt-oss-120b`, Gemini Flash (non-personal prompts
  only — free tier may train on data), OpenRouter `:free` models, Ollama
  `phi4-mini` offline fallback. Per-provider daily counters, 429 rotation,
  80% budget guard, privacy classifier keeps memory/files/personal prompts
  off free tiers. `qwen/qwen3.8-27b` is never used (reserved elsewhere).
- **Real control**: dynamic installed-app discovery, open/close/focus apps
  and windows, document create/read/edit (.docx/.pdf/.txt/.md), fuzzy
  filename matching, session context ("open the first one",
  "close all of them").
- **Tab awareness (V3.1)**: JET tracks every browser tab it opens.
  "Move to the YouTube tab", "switch to the other tab", "close the
  Wikipedia tab" work via CDP (if available) → UI Automation → verified
  Ctrl+Tab cycling. Tracked tabs are never claimed not to exist just
  because they are not foreground.
- **Direct answers**: Open-Meteo weather/AQI, server-side web search,
  page fetch, RSS news — fetched and described by JET itself.
- **Quantum-core orb**: amber/gold Canvas particle sphere (900/1,700/2,600
  particles), state-reactive, orb-only minimal UI with slide-in details.
- **Desktop aura app (`desktop_app.py`)**: frameless transparent always-on-top pywebview (WebView2) window showing ONLY the quantum orb — greeting expanded, then mini-orb overlay; wake/click expands, tray, single instance, hidden backend, no browser/localhost visible. `install_jet_app.bat` creates the JET shortcut. No Rust needed.
- **Tauri app (Brick 4, `src-tauri/`, future shell)**: boot full orb greeting shrinking to a
  draggable always-on-top transparent mini-orb, tray, Ctrl+Alt+J hotkey,
  autostart, single instance, Python sidecar managed for you. Build steps and
  the laptop verification checklist: `docs/BRICK4-TAURI.md`. Not yet compiled
  on Windows.
- **Memory + behaviour learning (Brick 5)**: "remember that…", "forget…",
  "what do you remember", pattern mining from the action log (app-by-hour,
  repeated sequences, corrections, humour), nightly local consolidation with
  confidence/decay, proactive offers with accept/reject tuning, named routines
  only after your approval. Personal memory never goes to Gemini/OpenRouter.
- **Sync + Android (Brick 6)**: optional Supabase sync (`core/sync.py`),
  AES-256-GCM client-side encryption, allowlisted collections only — never raw
  audio, voiceprint, files or keys; disabled without credentials. Android
  Kotlin/Compose app in `android/` (orb overlay, wake foreground service,
  accessibility control) — sideload guide in `android/README.md`; not yet
  compiled (needs Android Studio).
- **Screen understanding + installer (Brick 7)**: confirm-gated
  `read_screen`/`describe_screen` (local OCR first, sensitive-content guard,
  images never to free-tier providers by default), UI Automation helpers,
  performance guards for 8 GB RAM, first-run setup wizard at `/setup`,
  installer scripts/config in `installer/` + `docs/INSTALLER.md`.

## Requirements

- Windows 64-bit, Python 3.11/3.12 (`py -3.12`)
- Free API keys in `.env` (never commit `.env`):
  - `GROQ_API_KEY` — console.groq.com (cloud brain/Whisper)
  - `GEMINI_API_KEY` — aistudio.google.com (optional overflow)
  - `OPENROUTER_API_KEY` — openrouter.ai (optional; `:free` models only,
    no credit needed)
- Optional: Ollama with `phi4-mini` for offline fallback

Groq free limits (confirmed Dec 2026): per model 10 requests/min,
100 requests/day, 8K tokens/min, 200K tokens/day.

## Install (Windows PowerShell)

```powershell
cd D:\JET
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set your keys (no quotes, no spaces)
```

First run downloads the Vosk wake model (~40 MB); owner-voice enrollment
needs the speaker model under `models/speaker/`.

## Run (dev only — browser dashboard)

For development/debugging only: double-click `run_jet.bat`, or
`.\.venv\Scripts\python.exe server.py`, then open
`http://127.0.0.1:8765`. Normal use is the JET app shortcut above.
Enroll your voice in Settings → Owner Voice Verification, then just talk:
"Yo Jet, what's the weather today and tomorrow?"

Autostart at Windows login: `.\install_autostart.bat`
(remove with `.\remove_autostart.bat`).

## Tests

```powershell
.\.venv\Scripts\python.exe test_desktop_app.py # aura app window/backend/bats (mocked)
.\.venv\Scripts\python.exe test_v31.py          # humour/tabs/barge-in (mocked, no keys)
.\.venv\Scripts\python.exe test_jet.py          # core + live Groq
.\.venv\Scripts\python.exe test_groq_limits.py  # rotation/budget/Whisper routing
.\.venv\Scripts\python.exe test_brick3.py       # personality + providers
.\.venv\Scripts\python.exe test_v2.py --mock-llm # context/apps/docs/voice gate
.\.venv\Scripts\python.exe test_handsfree.py    # wake/VAD/barge-in
.\.venv\Scripts\python.exe test_live_data.py    # weather/search/news
.\.venv\Scripts\python.exe test_brick4.py       # Tauri config/sidecar logic (mocked)
.\.venv\Scripts\python.exe test_brick5.py       # memory/learning (synthetic logs)
.\.venv\Scripts\python.exe test_brick6.py       # sync crypto/denylist + Android structure
.\.venv\Scripts\python.exe test_brick7.py       # screen guard/UIA/perf/setup (mocked)
```

## Safety

40 whitelisted tools only; no arbitrary shell/PowerShell, no file deletion,
no sending messages/emails; file access restricted to Home/Desktop/
Documents/Downloads/`D:\Clips`; confirmation before lock PC, document
edits, unsaved-window closes and force-kills; max 8 tool steps per request;
every action logged to SQLite. Secrets live only in the gitignored `.env`.

## Roadmap

All seven bricks are code-complete in the repo. Remaining is live
verification on the target hardware: Windows compile/run of the Tauri shell
+ installer, real-room voice/humour/tab/barge-in retest, Android Studio
build + phone test, live Supabase roundtrip, Ollama `phi4-mini` install.
See `learning.md` section 9 for the exact checklist.
