# Op Finder — Telegram Worker

Telethon-based MTProto worker that periodically scans the Telegram channels
listed in `discovery_sources` (where `source_type = 'telegram'`) and forwards
opportunity-shaped posts to the existing Supabase edge function
`discover-events` for LLM extraction + dedup + insert.

Why MTProto instead of `t.me/s/` HTML scraping:
- gets the full text of every post (HTML preview truncates / drops media)
- no rate-limit / IP block from Telegram's web preview
- works on channels that disable web preview entirely
- legal: official Telegram client API, public channels only

## Architecture

```
discover_sources (source_type=telegram, next_run_at <= now)
  └── this worker (Fly.io)
        └── Telethon (MTProto, public channels)
              └── pre-filter posts by keywords (~80% drop)
                    └── POST {source_id, prefetched_text}
                          └── discover-events (Supabase edge fn)
                                └── Llama 3.3 70B (CF Workers AI)
                                      └── pgvector embeddings + dedup
                                            └── events table
```

## One-time setup

1. Get `TG_API_ID` and `TG_API_HASH` from <https://my.telegram.org>.
2. Authorize a Telethon session locally:

   ```bash
   pip install -r requirements.txt
   TG_API_ID=... TG_API_HASH=... TG_PHONE=+7... python3 auth_session.py
   ```

   Telegram will SMS you a code. Paste it. If you have 2FA, paste your password.
   The script prints `TG_STRING_SESSION` — copy it.

3. Deploy on Fly.io:

   ```bash
   fly launch --copy-config --name op-finder-tg-worker --no-deploy
   fly secrets set \
     TG_API_ID=...               \
     TG_API_HASH=...              \
     TG_STRING_SESSION='...'      \
     SUPABASE_URL=https://<ref>.supabase.co \
     SUPABASE_SERVICE_ROLE_KEY=eyJ...
   fly deploy
   ```

## Local testing

```bash
export TG_API_ID=...
export TG_API_HASH=...
export TG_STRING_SESSION='...'
export SUPABASE_URL=https://<ref>.supabase.co
export SUPABASE_SERVICE_ROLE_KEY=eyJ...
RUN_ONCE=1 python3 worker.py
```

Tweakable env:
- `POLL_INTERVAL_SEC` (default 300) — main-loop sleep
- `POSTS_PER_CHANNEL` (default 30) — recent posts to inspect per channel
- `POST_LOOKBACK_DAYS` (default 14) — older posts skipped
- `PREFETCH_MAX_CHARS` (default 10000) — cap before sending to edge fn
- `RUN_ONCE=1` — single pass then exit
