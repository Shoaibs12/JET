# Changelog

All notable changes to JET are documented here, following
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). JET is
pre-1.0; entries are dated build milestones. Full engineering history
with lessons: [`learning.md`](learning.md).

## [Unreleased]

### Added
- Professional repo: README, MIT license, contributing/security/
  conduct docs, CI, issue/PR templates, architecture & roadmap docs.

## [0.7.0] - 2026-12-20

### Added
- Desktop aura app (`desktop_app.py`): frameless transparent quantum
  orb via pywebview/WebView2, expanded greeting → 160px mini-orb,
  tray, drag/click/double-click, `install_jet_app.bat` shortcuts,
  autostart. No browser, no visible localhost.

### Fixed
- Black-square window: pywebview transparency is unsupported on
  Windows, so Win32 layered-window color-key transparency is applied
  (top-level + child HWNDs, reapplied on resize). White-box glitch and
  mini-orb scrollbar removed; HUD bars hidden in app mode.

## [0.6.0] - 2026-12-19

### Added
- Brick 4: Tauri 2 shell (`src-tauri/`) with sidecar management, tray,
  hotkey, boot orb → mini-orb (code-complete, uncompiled).
- Brick 5: memory & behaviour learning — facts, pattern mining,
  nightly consolidation, proactive offers, approved routines.
- Brick 6: client-side-encrypted Supabase sync + Android app skeleton
  (Kotlin/Compose, floating orb, accessibility control).
- Brick 7: confirm-gated screen reading (local OCR, sensitive-content
  guard), setup wizard, performance guards, installer config.
- Fix V3.1: FRIDAY humour actually shows (default 55, casual-chat
  default), browser tab awareness + `switch_tab`, natural barge-in
  (speaking interrupts JET, no "Jet stop" needed).

### Fixed
- OpenRouter stale-environment-variable shadowing: `.env` now always
  wins over process environment.

## [0.5.0] - 2026-12-15

### Added
- Brick 3: one personality, three modes (JARVIS/FRIDAY/EDITH),
  humour/formality sliders, `run diagnostics`.
- Multi-provider privacy brain: Groq → Gemini → OpenRouter `:free` →
  Ollama, per-provider budgets, 429 rotation, token economy.
  Personal data never routes to free-tier Gemini/OpenRouter.

## [0.4.0] - 2026-12-13

### Added
- V2: conversation context & reference resolution ("open the first
  one", "close the tab"), installed-app discovery, window/tab control,
  create/read/edit documents, fuzzy filename matching, barge-in,
  sherpa-onnx owner-voice gate, capabilities honesty.
- Direct-answer live data: weather (Open-Meteo), news (RSS), web
  search/fetch — answered directly, never deflected to a page.
- Hands-free wake phrases with local Vosk spotting, VAD endpointing,
  follow-up window; quantum-core orb visual (amber/gold, Canvas 2D).
- Groq free-tier limit handling: model rotation, daily budget counter,
  80% warning, local STT for short clips.

## [0.1.0] - 2026-12-13

### Added
- Phase 1A: Python/FastAPI core, SQLite memory, rule commands,
  whitelisted tools, Groq brain, voice in/out, orb UI, startup
  greeting, `learning.md` builder memory.
