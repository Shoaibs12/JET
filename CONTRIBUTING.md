# Contributing to JET

Thanks for helping build JET. Please read this first — it keeps the
project safe, honest and runnable on low-spec hardware.

## Before you start

1. **Read [`learning.md`](learning.md).** It is the project's memory:
   decisions, failed approaches, lessons, and the honest verified vs
   unverified status. Update it at the end of every change; never
   delete a lesson (mark it superseded).
2. Check [docs/ROADMAP.md](docs/ROADMAP.md) and open issues so work
   lands in the right brick.

## Ground rules

- **Never commit secrets.** API keys live only in local `.env`
  (gitignored). No keys, tokens, voiceprints, `jet.db`, or personal
  data in commits, issues, or screenshots.
- **Whitelisted tools only.** The LLM must never gain arbitrary shell,
  file deletion, or message-sending ability. Dangerous actions require
  confirmation. Path access stays sandboxed.
- **Privacy router is sacred.** Personal prompts, memory and file
  contents must never route to Gemini/OpenRouter free tiers.
- **Low-spec first.** Target: Ryzen 5 5500U, 8 GB RAM. No WebGL, no
  heavy always-on models, cap threads, lazy-load models.
- **Honest verification.** Mocked/synthetic tests are labelled as
  such. Don't claim a Windows/Android/real-room behaviour works until
  it was tested there.
- **Free-tier friendly.** Prefer local rules (0 LLM cost), respect
  provider rate limits, never add retry loops that burn quota.

## Development setup (Windows)

```bat
git clone https://github.com/Shoaibs12/JET.git
cd JET
copy .env.example .env
:: add your GROQ_API_KEY to .env
install_jet_app.bat
```

## Tests

Mocked suites (run anywhere, also in CI):

```bat
python test_v31.py
python test_desktop_app.py
python test_brick4.py
python test_brick5.py
python test_brick6.py
python test_brick7.py
```

Live suites need Windows, a mic and API keys: `test_jet.py`,
`test_groq_limits.py`, `test_handsfree.py`, `test_live_data.py`,
`test_v2.py`, `test_brick3.py`. Add or extend a test for every fix;
a bug fix without a regression test will be asked for one.

## Pull requests

- Small, focused PRs with a clear title (`Fix: …`, `Brick 5: …`).
- Describe what changed, how it was tested, and what remains
  unverified (especially Windows/Android/real-room behaviour).
- Update `learning.md` and `CHANGELOG.md` in the same PR.
- CI must pass (compile, mocked tests, JS syntax).

## Code style

Python 3.11+, `ruff` config in `pyproject.toml`. Keep modules in
`core/` decoupled: router decides, brain thinks, tools act, wake
listens, memory remembers. Comment *why*, not *what*.

By contributing you agree your contributions are licensed under the
[MIT License](LICENSE) and you will follow the
[Code of Conduct](CODE_OF_CONDUCT.md).
