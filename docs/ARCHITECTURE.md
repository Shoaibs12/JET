# JET Architecture

JET is a single local-first system: one brain, deterministic rules for
simple commands, whitelisted tools for actions, verify-after-action,
SQLite memory. No multi-agent swarm.

## Layers

| Layer | Where | Responsibility |
|---|---|---|
| Aura app | `desktop_app.py`, `static/` | Frameless transparent quantum orb (pywebview/WebView2 + Win32 color-key), tray, expand/shrink, drag |
| Tauri shell | `src-tauri/` | Alternative launcher: sidecar mgmt, tray, hotkey, autostart (uncompiled) |
| Server | `server.py` | FastAPI + WebSocket on internal `127.0.0.1:8765`, greeting, diagnostics, telemetry |
| Wake/voice | `core/wake.py`, `core/voice.py`, `core/speaker.py` | Local wake spotting (Vosk), VAD, natural barge-in, owner-voice gate (sherpa-onnx embedding), STT/TTS |
| Router | `core/router.py` | Deterministic rules first (0 LLM cost); defers references/ambiguity to brain |
| Brain | `core/brain.py`, `core/personality.py`, `core/context.py` | Multi-provider routing, privacy classifier, JARVIS/FRIDAY/EDITH personality, session context |
| Tools | `core/tools.py`, `core/windows_ctrl.py`, `core/documents.py`, `core/screen.py` | Whitelisted actions: apps/windows/tabs, files, documents, live data, screen |
| Memory | `core/memory.py`, `core/learning_engine.py` | Facts, action log, pattern mining, consolidation, offers, routines |
| Sync | `core/sync.py`, `docs/supabase-schema.sql` | Optional AES-256-GCM encrypted Supabase sync, signed cross-device commands |
| Android | `android/` | Kotlin/Compose orb, overlay, wake service, accessibility control |

## Request flow

1. Wake phrase (local) or click expands the aura; VAD captures speech.
2. Owner gate verifies the speaker (when enrolled).
3. STT: local faster-whisper for short clips, Groq Whisper otherwise.
4. Router tries deterministic rules; complex/reference requests go to
   the brain with session context + relevant facts.
5. Brain picks a provider by privacy class and budget:
   Groq (tools/private) → Gemini (non-personal) → OpenRouter `:free`
   → Ollama offline. Personality prompt is identical across providers.
6. Tool calls execute through the whitelist, verify results, and log
   to `action_log`. Dangerous actions confirm first.
7. Reply is spoken (Edge TTS, Piper fallback) with markdown stripped;
   speaking over JET barges in and becomes the next command.

## Key decisions

- **Hybrid brain, not pure local or pure API** — 8 GB RAM cannot run a
  good local LLM always-on; free cloud tiers are rate-limited, so
  rules + rotation + token economy keep JET responsive all day.
- **Privacy by routing** — free Gemini/OpenRouter may train on data,
  so personal content is classified and kept on Groq/Ollama only.
- **Canvas 2D orb** — no WebGL/`shadowBlur`; DPR capped, pauses when
  hidden, particle presets Low/Medium/High for low-spec GPUs.
- **Color-key transparency** — pywebview `transparent=True` is
  unsupported on Windows/WebView2; Win32 layered-window color-key
  makes black pixels see-through/click-through (see `learning.md`).
- **Learning without retraining** — memory, patterns, routines and
  prompt context; no model-weight training on the laptop.
- **Local-first sync** — each device owns its SQLite; Supabase only
  carries encrypted facts/reminders/routines/settings/commands.
  Raw audio, voiceprints, files and keys never leave the device.

## Safety boundaries

No arbitrary shell, no file deletion, no message sending, sandboxed
paths, max tool steps per request, confirmation for dangerous
actions, honest failure reporting. See [SECURITY.md](../SECURITY.md).
