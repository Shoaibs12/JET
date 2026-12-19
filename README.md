# JET — Jarvis-style personal AI assistant

Local-first, voice-controlled Windows assistant with a quantum-core orb UI,
built for low-spec hardware (Ryzen 5 5500U, 8 GB RAM, integrated graphics).
JET addresses you as "sir" (configurable), answers live questions directly
(weather/news/search fetched server-side, never "go check this page"), and
only ever calls whitelisted tools with confirmation before dangerous actions.

Current state: **Brick 3 + Fix V3.1** (see `learning.md` for the full,
honest build/test history — read it before changing anything).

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

## Run

Double-click `run_jet.bat`, or `.\.venv\Scripts\python.exe server.py`,
then open `http://127.0.0.1:8765`. Enroll your voice in
Settings → Owner Voice Verification, then just talk:
"Yo Jet, what's the weather today and tomorrow?"

Autostart at Windows login: `.\install_autostart.bat`
(remove with `.\remove_autostart.bat`).

## Tests

```powershell
.\.venv\Scripts\python.exe test_v31.py          # humour/tabs/barge-in (mocked, no keys)
.\.venv\Scripts\python.exe test_jet.py          # core + live Groq
.\.venv\Scripts\python.exe test_groq_limits.py  # rotation/budget/Whisper routing
.\.venv\Scripts\python.exe test_brick3.py       # personality + providers
.\.venv\Scripts\python.exe test_v2.py --mock-llm # context/apps/docs/voice gate
.\.venv\Scripts\python.exe test_handsfree.py    # wake/VAD/barge-in
.\.venv\Scripts\python.exe test_live_data.py    # weather/search/news
```

## Safety

30 whitelisted tools only; no arbitrary shell/PowerShell, no file deletion,
no sending messages/emails; file access restricted to Home/Desktop/
Documents/Downloads/`D:\Clips`; confirmation before lock PC, document
edits, unsaved-window closes and force-kills; max 8 tool steps per request;
every action logged to SQLite. Secrets live only in the gitignored `.env`.

## Roadmap

Brick 4: Tauri app (boot full-screen orb → mini-orb overlay, tray, hotkey,
autostart; localhost disappears). Brick 5: memory + behaviour learning.
Brick 6: Supabase sync + Android app. Brick 7: screen understanding,
deeper control, installer. See `learning.md`.
