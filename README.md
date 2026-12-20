<div align="center">

# JET

### A Jarvis-style personal AI servant — just the quantum aura.

[![CI](https://github.com/Shoaibs12/JET/actions/workflows/ci.yml/badge.svg)](https://github.com/Shoaibs12/JET/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![Platform: Windows](https://img.shields.io/badge/platform-Windows-0078D6)
![License: MIT](https://img.shields.io/badge/license-MIT-green)

<img src="orb_preview.png" alt="JET quantum-core orb" width="420">

**Local-first · Hands-free · Owner-voice only · Built for low-spec hardware**

</div>

JET is a voice-controlled personal AI assistant for Windows. No browser
tab, no dashboard: JET greets you expanded at login, then shrinks to a
small glowing quantum orb floating over your desktop. Say *"Yo Jet…"*
and it expands, listens, acts, answers out loud, and shrinks back. It
addresses you as "sir" (configurable), fetches live data and answers
directly instead of telling you to check a page, and only ever calls
whitelisted tools — with confirmation before anything dangerous.

## Features

- **Quantum aura app** — frameless, transparent, always-on-top orb
  (Win32 layered-window color-key; no window chrome, no localhost page).
  Expanded greeting → 160px mini-orb bottom-right. Click to expand,
  drag to move, double-click to shrink, tray icon for control.
- **Completely hands-free** — local wake phrases (*Hey/Yo/Hi/Hello/Oho/
  Okay Jet*, *Jet wake up*), VAD endpointing, follow-up window, and
  **natural barge-in**: start speaking and JET stops and listens.
- **Owner-voice only** — enroll once (5 phrases); only a 512-d
  embedding is stored, never audio. Other voices are ignored.
- **One personality, three modes** — JARVIS (formal butler), FRIDAY
  (dry situational humour, never during errors), EDITH (guardian:
  verifies actions, `run diagnostics`). Say *"be serious"* / *"lighten up"*.
- **Multi-provider brain that never starves** — local rules first
  (zero LLM cost), then Groq → Gemini → OpenRouter `:free` → Ollama.
  Privacy router: personal data **never** goes to Gemini/OpenRouter.
- **Real computer control** — installed-app discovery, apps/windows/
  browser tabs (*"move to the YouTube tab"*), fuzzy file search,
  documents, screenshots, reminders — verified, failures honest.
- **Direct answers** — weather, news, web search fetched server-side
  and spoken as answers with sources.
- **Memory & behaviour learning** — facts with correct/forget, pattern
  mining, nightly consolidation, proactive offers, approved routines.
- **Sync + Android (code-complete)** — client-side-encrypted Supabase
  sync (disabled until configured) and a Kotlin/Compose Android app.
- **Screen understanding** — confirm-gated, local OCR first, sensitive
  content withheld.
- **Low-spec friendly** — Ryzen 5 5500U / 8 GB RAM target: Canvas 2D
  orb, lazy models, thread caps, free-tier token economy.

## Quick start (Windows)

Requirements: Windows 10/11 64-bit, Python 3.11/3.12, free
[Groq API key](https://console.groq.com/keys). Edge WebView2 is
already on Windows 10/11.

```bat
git clone https://github.com/Shoaibs12/JET.git
cd JET
copy .env.example .env
:: edit .env and add your GROQ_API_KEY (never commit .env)
install_jet_app.bat
```

Then double-click the **JET** shortcut on your Desktop. Optional:
`install_autostart.bat` for a greeting at every login. Already cloned?
`git pull`, quit JET from the tray, relaunch — no reinstall needed.

## Configuration

Secrets live only in local `.env` (gitignored — **never commit keys**).
Copy [.env.example](.env.example):

| Variable | Required | Purpose |
|---|---|---|
| `GROQ_API_KEY` | Yes | Primary brain + Whisper STT |
| `GEMINI_API_KEY` | No | Overflow, **non-personal** prompts only |
| `OPENROUTER_API_KEY` | No | Deep overflow, `:free` models |
| `SUPABASE_URL` / `SUPABASE_KEY` / `SYNC_PASSPHRASE` | No | Encrypted sync |
| `JET_DISABLE_HANDSFREE` | No | `1` disables wake listening |

Voice, wake phrases, humour/formality, provider order, quiet hours and
location live in JET's Settings UI. Groq free tier is 100 requests/day
per model; JET rotates models and shows a daily budget counter.

## Usage — just talk

| Say | JET does |
|---|---|
| "Yo Jet, weather today and tomorrow?" | Answers directly, out loud |
| "Open Brave and start YouTube" … "move to the Wikipedia tab" | Real tab control |
| "Search my resume in Downloads" … "open the first one" | Fuzzy find + open |
| "Create a Word file" … "Hello World" | Creates and opens it |
| "Be serious" / "Lighten up" | Personality flavour |
| *(talk over JET mid-sentence)* | Stops, listens, runs new command |
| "Run diagnostics" | EDITH health check |
| "Remember that…" / "Forget that…" | Memory facts |

## Architecture

```mermaid
flowchart TB
    Aura["Quantum aura app<br/>desktop_app.py · WebView2 · color-key"]
    Server["server.py · FastAPI (internal 127.0.0.1:8765)"]
    Wake["Wake + barge-in + owner gate"]
    Router["Rule router (0 LLM cost)"]
    Brain["Brain + privacy router + personality"]
    Tools["Whitelisted tools"]
    Memory["Memory & learning · SQLite"]
    Providers["Groq → Gemini → OpenRouter :free → Ollama"]
    Sync["Encrypted sync → Supabase"]
    Android["Android app (Kotlin/Compose)"]
    Aura --> Server
    Wake --> Server
    Server --> Router
    Router -->|simple| Tools
    Router -->|complex| Brain
    Brain --> Providers
    Brain --> Tools
    Tools --> Memory
    Memory -.-> Sync
    Sync -.-> Android
```

Details: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). Localhost is
internal plumbing only. A Tauri shell lives in `src-tauri/`
([docs/BRICK4-TAURI.md](docs/BRICK4-TAURI.md)); the pywebview aura app
is the supported launcher (no Rust toolchain needed).

## Project structure

```text
JET/
├── desktop_app.py   # Aura app window (frameless, transparent, tray)
├── server.py        # FastAPI + WebSocket backend (internal only)
├── core/            # Brain, personality, router, tools, wake, memory,
│                    # learning, sync, screen, speaker, windows control
├── static/          # Quantum orb UI + app bridges + setup wizard
├── src-tauri/       # Tauri 2 shell (alternative launcher)
├── android/         # Kotlin/Compose Android app
├── docs/            # Architecture, roadmap, installer, Supabase schema
├── installer/       # Install scripts / bundle config
├── test_*.py        # Mocked + live test suites
├── learning.md      # Builder memory: decisions, lessons, honest status
└── config.json      # Non-secret settings
```

## Roadmap & status

"Code-complete" = implemented + mocked tests pass; final proof is a
real session on target hardware. See [docs/ROADMAP.md](docs/ROADMAP.md)
and [learning.md](learning.md).

| Brick | Scope | Status |
|---|---|---|
| 1 | Core, orb, rules, tools, live answers, greeting | ✅ Verified live |
| 2 | Context, app/window/tab control, documents, barge-in, owner voice | ✅ Built; enrollment/real-room retest pending |
| 3 | Personality + multi-provider privacy brain | ✅ Verified live |
| V3.1 | FRIDAY humour, tab switching, natural barge-in | ✅ Built; real-session retest pending |
| 4 | Desktop app: boot orb → mini-orb, tray, hotkey, autostart | ✅ Aura app shipped; Tauri uncompiled |
| 5 | Memory & behaviour learning | ✅ Code-complete |
| 6 | Encrypted sync + Android | 🟡 Needs Supabase project + device build |
| 7 | Screen understanding, setup wizard, installer | 🟡 Hardware check pending |

## Development & testing

```bat
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python test_v31.py
.venv\Scripts\python test_desktop_app.py
```

Mocked suites (also in CI): `test_v31.py`, `test_desktop_app.py`,
`test_brick4.py`–`test_brick7.py`. Live suites need Windows/mic/keys:
`test_jet.py`, `test_groq_limits.py`, `test_handsfree.py`,
`test_live_data.py`, `test_v2.py`, `test_brick3.py`. Read
[learning.md](learning.md) before changing anything. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Privacy & safety

- **Local-first:** wake listening on-device; memory/voiceprint in
  local SQLite; nothing streams while idle.
- **Privacy router:** personal prompts/memory/files never go to
  Gemini/OpenRouter free tiers.
- **Whitelisted tools only:** no arbitrary shell, deletion, or
  message sending; dangerous actions confirm first; sandboxed paths.
- **Secrets:** keys only in local `.env`; sync is client-side
  encrypted; audio/voiceprint/files/keys never sync.
- Owner-voice is convenience security, not banking-grade. See
  [SECURITY.md](SECURITY.md).

## FAQ / troubleshooting

**Black square instead of floating aura?** Quit old JET from the tray
(Quit JET), `git pull` in D:\JET, relaunch the JET shortcut — no
reinstall needed. Transparency is layered: WebView2
`DefaultBackgroundColor` alpha=0 + Win32 color-key on the window and
all child windows, reapplied for the first 10 seconds and on every
expand/shrink; if the color-key fails, the window is clipped to a
circle so no square corners remain (force with `JET_AURA_CIRCLE=1`).
Tray → "Transparency check" reapplies and logs. Still square? Send
the `jet_app.log` lines containing `webview2-alpha`, `color-key`,
`circle-region` and `transparency check`.

**Why a localhost server?** Internal plumbing; the aura app starts it
hidden. Browser mode (`run_jet.bat`) is developer-only.

**JET ignores me / listens to everyone?** Enroll your voice in
Settings → Owner Voice. Typed/push-to-talk always work.

**Humour missing/too much?** Settings → Personality slider, or say
"lighten up" / "be serious". Never jokes during errors.

**Rate-limited?** Groq free = 100/day/model. Add free Gemini/
OpenRouter keys to `.env`; JET rotates automatically.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and
[Code of Conduct](CODE_OF_CONDUCT.md). Never include keys or personal
data in issues/commits.

## License

[MIT](LICENSE) © JET contributors.
