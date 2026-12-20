# Security Policy

## Supported versions

JET is pre-1.0 and developed on `main`. Security fixes land on `main`;
please run the latest commit.

## Reporting a vulnerability

Please **do not** open a public issue for security problems. Use
GitHub's private vulnerability reporting (Security tab → Report a
vulnerability) or contact the maintainer privately. Include steps to
reproduce and impact; never include real API keys or personal data.

## Security model (what JET guarantees)

- **Secrets stay local.** API keys live only in `.env` (gitignored),
  never in the repo, logs, sync payloads or prompts to other providers.
- **Local-first listening.** Wake-word detection runs on-device;
  nothing streams to the cloud while idle. Only a 512-d voice
  embedding is stored — never raw audio.
- **Whitelisted tools.** The LLM can only call registered tools with
  validated arguments: no arbitrary shell/PowerShell, no file
  deletion, no sending messages/email. Dangerous actions (lock PC,
  edit documents, force-quit, screen reading) require confirmation.
- **Path sandbox.** File access is restricted to user home, Desktop,
  Documents, Downloads and configured folders.
- **Privacy routing.** Personal prompts, memory and file contents are
  never sent to Gemini/OpenRouter free tiers.
- **Encrypted sync.** Optional Supabase sync is AES-256-GCM
  client-side encrypted; audio, voiceprints, files and keys never sync.
- **Screen safety.** Screen reading is confirm-gated, local OCR first,
  and sensitive content (passwords, banking, OTPs, card numbers) is
  withheld/redacted.

## Known limits

Owner-voice gating is convenience security, not authentication —
recordings may pass, so dangerous actions still confirm. JET will
never bypass passwords, OTPs, lock screens, UAC or CAPTCHAs; it asks
you to perform those steps.
