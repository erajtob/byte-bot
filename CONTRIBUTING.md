# Contributing

Thanks for helping improve byte-bot.

For bugs and focused improvements, start with a public
[issue](https://github.com/erajtob/byte-bot/issues). Keep changes small enough to
review independently and avoid unrelated refactors.

## Development

Python 3.12+ and uv are required.

~~~bash
git clone https://github.com/erajtob/byte-bot.git
cd byte-bot
uv sync --frozen

uv run python -m unittest discover -s tests -v
uv run ruff check .
uv run python scripts/render_public_assets.py --check
git diff --check
~~~

Tests should be offline, deterministic, and use synthetic data. Do not make tests
depend on a developer's home directory, real Telegram account, private project,
or live coding-agent session.

Good first contribution areas include TUI polish, Byte themes, documentation, synthetic
fixtures, adapter-contract tests, accessibility, and compatibility research. Native
adapter changes must keep source parsing narrow and versioned; do not add arbitrary
plugin execution, shell interpolation, or remote control paths as a shortcut.

## Security and privacy

Never commit or paste tokens, pairing details, credentials, private transcripts,
raw agent logs, or sensitive local paths.

For ordinary bugs, use synthetic or redacted examples. For a vulnerability, follow
[SECURITY.md](SECURITY.md) and use the private reporting route rather than a public
issue.

Changes that expand authority, data disclosure, supported agent behavior, or
authentication boundaries need especially careful review. byte-bot should stay
an observer unless a future action path is explicitly designed and separately
reviewed.
