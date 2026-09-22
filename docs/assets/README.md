# Assets

The checked-in SVGs are original synthetic byte-bot artwork and demo output:

- `byte-wordmark.svg` — face-only Byte wordmark;
- `dashboard-demo.svg` — short synthetic activity/intervention animation;
- `status-demo.svg` — deterministic screenshot from the real Textual demo scenario;
- `telegram-preview.svg` — synthetic mobile status/navigation preview.

They contain no live session, user, machine, chat, token, path, or credential data.
Regenerate and verify them with:

```bash
uv run python scripts/render_public_assets.py
uv run python scripts/render_public_assets.py --check
```

Do not replace these with redacted real screenshots. Real local screenshots can retain
paths, session IDs, model/provider details, terminal metadata, or other private context.

The assets are distributed under the repository's [MIT License](../../LICENSE).
