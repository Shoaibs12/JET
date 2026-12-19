# JET Android (BRICK 6 skeleton)

Kotlin + Jetpack Compose companion for the laptop JET. Orb-only UI, same
personality (JARVIS/FRIDAY/EDITH, "sir"), same brain routing and privacy
rules, encrypted Supabase sync with the laptop.

**Status: skeleton, NOT compiled yet.** It was written in the Linux workspace
with no Android SDK, so the first real build happens in Android Studio on
the laptop. XML is validated and Kotlin is brace/structure-checked by
`../test_brick6.py`, but expect small first-build fixes.

## What's here

| Piece | File | State |
|---|---|---|
| Orb UI (Compose, amber quantum core) | `app/.../MainActivity.kt`, `orb/OrbView.kt` | Written |
| Floating mini-orb overlay | `service/FloatingOrbService.kt` | Written (drag + tap-to-open) |
| Wake listening foreground service | `service/WakeForegroundService.kt` | Mic loop + VAD real; wake model TODO |
| Screen read/tap/type | `service/JetAccessibilityService.kt` | Written; tap/type need confirmation |
| Brain routing | `brain/BrainRouter.kt` | Groq → Gemini (non-personal) → OpenRouter → offline |
| Sync | `sync/SyncClient.kt` | Pull/decrypt/HMAC-verify written; push/queue stub |

## Build & sideload (no Play Store)

1. Install Android Studio on the laptop, open this `android/` folder, let
   Gradle sync (downloads AGP/Kotlin/Compose — needs internet once).
2. On the phone: Settings → About → tap Build number 7× (Developer options),
   then enable **USB debugging**. Plug in USB, accept the RSA prompt.
3. Android Studio → Run ▶ (installs debug APK directly), **or** Build →
   Build APK(s), copy `app/build/outputs/apk/debug/app-debug.apk` to the
   phone and tap it (allow "install unknown apps" for your file manager).
   Debug APK is fine for personal sideloading; no signing key needed.

## Permissions (each asked in-app, grant only what you use)

- **Microphone** — wake listening + voice commands. Audio stays on-device
  until a wake word fires; nothing is stored or uploaded raw.
- **Notifications** (Android 13+) — the wake service's persistent
  "JET is listening" notification. Required for a mic foreground service.
- **Display over other apps** — floating orb. Settings → Apps → JET →
  Display over other apps.
- **Accessibility** ("JET screen control") — read screen text; tap/type only
  after you confirm each action. Password fields are never read.
  Settings → Accessibility → Installed apps → JET.
- **Battery**: some phones kill foreground services aggressively; if wake
  listening stops, set JET battery usage to "Unrestricted".

## Keys & sync setup

- API keys (Groq/Gemini/OpenRouter) are entered in-app and stored in
  app-private storage. Never hardcode them, never sync them.
  TODO before daily use: move key storage to Android Keystore /
  EncryptedSharedPreferences (noted in `BrainRouter.kt`).
- Sync: create a Supabase project, run `../docs/supabase-schema.sql`, then
  set the same `SUPABASE_URL`, `SUPABASE_KEY` (anon key) and
  `SYNC_PASSPHRASE` on laptop `.env` and in the app. Payloads are encrypted
  on-device (AES-256-GCM) before upload; Supabase only sees ciphertext.
  Without all three values, sync stays cleanly disabled on both sides.
- Never synced: raw audio, voiceprints, files/paths, API keys.

## Known gaps (next passes)

- Real wake-word model (openWakeWord/Vosk Android) + command capture + TTS.
- Sync push + offline queue + apply-remote into local DB (format fixed by
  `core/sync.py`; do not diverge).
- Keystore-backed key storage; settings screen for keys/sync/personality.
- Confirmation UI wiring for accessibility tap/type (`confirmAction`).
