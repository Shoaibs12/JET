# JET — Phase 1A

Local Jarvis-style personal AI assistant for Windows, built for low-spec hardware (Ryzen 5 5500U, 8 GB RAM, integrated graphics).

## Requirements

- Windows 64-bit
- Python 3.11 or 3.12 (`py -3.12`)
- Groq API key in `.env` (`GROQ_API_KEY=...`)
- Optional fallback: Ollama running locally at `http://localhost:11434` with `phi4-mini`

## Install (Windows PowerShell)

```powershell
cd D:\JET
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and set GROQ_API_KEY
```

## Run

Double-click `run_jet.bat` or run from PowerShell:

```powershell
.\run_jet.bat
```

Or run the backend directly:

```powershell
.\.venv\Scripts\python.exe server.py
```

Then open `http://127.0.0.1:8765` in your browser.

## Autostart (Windows Startup Folder)

Create a minimised Startup shortcut:

```powershell
.\install_autostart.bat
```

Remove the Startup shortcut:

```powershell
.\remove_autostart.bat
```

## Run Verification Tests

```powershell
.\.venv\Scripts\python.exe test_jet.py
.\.venv\Scripts\python.exe test_handsfree.py
.\.venv\Scripts\python.exe test_live_data.py
.\.venv\Scripts\python.exe test_v2.py
```

## V2 Features

- **Context & Coreference**: `SessionContext` tracks search results, opened files/apps/tabs, and pending clarifying questions across turns; phonetic/fuzzy matching resolves misheard filenames.
- **Window & App Control**: Dynamic Start Menu / Registry / install-dir app discovery (`open_app`, `close_app`, `close_window`, `close_tab`, `list_open_windows`, `focus_window`) with graceful `WM_CLOSE` and unsaved/force confirmations.
- **Documents**: `.docx` (via `python-docx`), `.pdf` (via `pypdf`), `.txt`, `.md` creation, recent lookup, chunked reading, and confirmation-gated editing.
- **Barge-In**: Always-on Vosk barge-in detection during TTS (`"Jet stop"`, `"stop"`, or wake phrases with echo suppression).
- **Owner Voice Verification**: Local 5-phrase enrollment & speaker embedding verification via `sherpa-onnx` (`models/speaker/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx`, CPU `<=4` threads; convenience security, push-to-talk and typed input always bypass).
