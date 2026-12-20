# JET Roadmap

Goal: a complete AI servant — always present, hands-free, human,
actually does things, knows you, connected laptop+phone, never
starved by free-tier limits. Built brick by brick; each brick gets a
real-session test before it is called done.

| Brick | Scope | Status |
|---|---|---|
| 1 | Core, orb, rules, tools, live answers, greeting | ✅ Verified live |
| 2 | Context, app/window/tab control, documents, barge-in, owner voice | ✅ Built; enrollment + real-room retest pending |
| 3 | JARVIS/FRIDAY/EDITH personality, multi-provider privacy brain | ✅ Verified live |
| V3.1 | FRIDAY humour, tab switching, natural barge-in | ✅ Built + mocked tests; real-session retest pending |
| 4 | Desktop app: boot orb → mini-orb, tray, hotkey, autostart | ✅ Aura app shipped; Tauri shell uncompiled |
| 5 | Memory & behaviour learning | ✅ Code-complete; needs real-use pattern quality |
| 6 | Encrypted Supabase sync + Android app | 🟡 Code-complete; needs project + device build |
| 7 | Screen understanding, setup wizard, installer | 🟡 Code-complete; hardware OCR/vision check pending |

## Verification checklist (hardware)

- [ ] Aura transparency/click-through/drag on Windows desktop
- [ ] Real-room humour, tab switching, natural barge-in
- [ ] Voice enrollment; other voices ignored
- [ ] Tauri compile (Rust) or retire shell in favour of aura app
- [ ] Supabase project + live encrypted roundtrip
- [ ] Android build, sideload, overlay/accessibility permissions
- [ ] Tesseract OCR + vision + UI Automation on real apps
- [ ] Ollama `phi4-mini` offline fallback
- [ ] RAM/FPS on Ryzen 5 5500U / 8 GB during a full day

## Later ideas

Custom acoustic wake-word models (openWakeWord), signed installer,
proactive-offer delivery surface (voice/UI), richer routines,
cross-device command UX.
