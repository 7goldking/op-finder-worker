"""
Op Finder — Telethon worker.

Periodically fetches public Telegram channels via MTProto, formats matching posts,
and forwards them to the existing Supabase edge function `discover-events` with
the `prefetched_text` field, which performs LLM extraction + dedup + insert.

Required environment variables (set as Fly.io secrets):
  TG_API_ID                   - Telegram API ID (int)
  TG_API_HASH                 - Telegram API hash (str)
  TG_STRING_SESSION           - StringSession from auth_session.py
  SUPABASE_URL                - https://<ref>.supabase.co
  SUPABASE_SERVICE_ROLE_KEY   - service-role JWT (kept on server only)

Optional:
  POLL_INTERVAL_SEC=300       - main-loop sleep between scans (default 5 min)
  POSTS_PER_CHANNEL=30        - how many recent posts to inspect per channel
  POST_LOOKBACK_DAYS=14       - skip posts older than this many days
  PREFETCH_MAX_CHARS=10000    - cap on prefetched text per source
  RUN_ONCE=1                  - run a single pass and exit (useful for cron / debugging)
"""
import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable

import httpx
from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    FloodWaitError,
    UsernameInvalidError,
    UsernameNotOccupiedError,
)
from telethon.sessions import StringSession

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("op-finder-tg")

# Match the looksLikeOpportunity in supabase/functions/discover-events/index.ts
KEYWORDS = [
    "грант", "стипенди", "стажиров", "конкурс", "хакатон",
    "олимпиад", "форум", "вакансия", "подача", "дедлайн",
    "волонтер", "обмен", "феллоушип", "летняя школ",
    "apply", "deadline", "fellowship", "scholarship", "internship",
    "hackathon", "competition", "grant ", "grants ", "mentorship",
    "application form", "submit your", "register now", "open call",
]
STRONG = re.compile(r"(register|apply now|подать заяв|регистраци|deadline)", re.I)


def looks_like_opportunity(text: str) -> bool:
    if not text:
        return False
    t = text.lower()
    if any(k in t for k in KEYWORDS):
        return True
    return bool(STRONG.search(text))


@dataclass
class Source:
    id: str
    name: str
    url: str
    schedule_min: int


def extract_username(url: str) -> str | None:
    """Pull the channel username out of a t.me URL."""
    m = re.search(r"t\.me/(?:s/)?([A-Za-z0-9_]+)", url)
    return m.group(1) if m else None


class Supa:
    def __init__(self, url: str, service_key: str) -> None:
        self.base = url.rstrip("/")
        self.service_key = service_key
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=20.0),
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Content-Type": "application/json",
            },
        )

    async def due_telegram_sources(self) -> list[Source]:
        """Sources of source_type=telegram that are due for a run."""
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        params = {
            "select": "id,name,url,schedule_min",
            "source_type": "eq.telegram",
            "enabled": "eq.true",
            "or": f"(next_run_at.is.null,next_run_at.lte.{now})",
            "order": "next_run_at.asc.nullsfirst",
            "limit": "20",
        }
        r = await self.client.get(f"{self.base}/rest/v1/discovery_sources", params=params)
        r.raise_for_status()
        return [
            Source(
                id=row["id"],
                name=row["name"],
                url=row["url"],
                schedule_min=row.get("schedule_min", 360),
            )
            for row in r.json()
        ]

    async def trigger_extract(self, source_id: str, prefetched_text: str) -> dict:
        """Call discover-events with prefetched text for a single source."""
        body = {"source_id": source_id, "prefetched_text": prefetched_text}
        r = await self.client.post(
            f"{self.base}/functions/v1/discover-events",
            json=body,
            timeout=httpx.Timeout(180.0, connect=20.0),
        )
        if r.status_code >= 400:
            log.error("discover-events %s: %s %s", source_id, r.status_code, r.text[:300])
        else:
            log.info("discover-events %s -> %s", source_id, r.text[:200])
        return r.json() if r.headers.get("content-type", "").startswith("application/json") else {}

    async def aclose(self) -> None:
        await self.client.aclose()


async def collect_posts(
    client: TelegramClient,
    username: str,
    *,
    limit: int,
    lookback_days: int,
    max_chars: int,
) -> str:
    """Fetch recent matching posts from a channel, format like discover-events expects."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    formatted: list[str] = []
    try:
        entity = await client.get_entity(username)
    except (UsernameInvalidError, UsernameNotOccupiedError):
        raise RuntimeError(f"channel @{username} does not exist")
    except ChannelPrivateError:
        raise RuntimeError(f"channel @{username} is private / unjoinable")

    async for msg in client.iter_messages(entity, limit=limit):
        if not msg or not msg.message:
            continue
        if msg.date and msg.date < cutoff:
            break
        text = msg.message.strip()
        if len(text) < 80:
            continue
        if not looks_like_opportunity(text):
            continue
        post_url = f"https://t.me/{username}/{msg.id}"
        date_str = (msg.date or datetime.now(timezone.utc)).isoformat()
        body = re.sub(r"\s+", " ", text)[:1200]
        formatted.append(
            f"[POST {len(formatted) + 1} · {date_str}]\nURL: {post_url}\n{body}"
        )
        if len(formatted) >= 20:
            break

    out = "\n\n".join(formatted)
    return out[:max_chars]


async def process_source(
    client: TelegramClient,
    supa: Supa,
    source: Source,
    *,
    limit: int,
    lookback_days: int,
    max_chars: int,
) -> None:
    username = extract_username(source.url)
    if not username:
        log.warning("skip source %s — could not extract username from %s", source.id, source.url)
        return
    log.info("scanning @%s (%s)", username, source.name)

    try:
        text = await collect_posts(
            client,
            username,
            limit=limit,
            lookback_days=lookback_days,
            max_chars=max_chars,
        )
    except FloodWaitError as e:
        log.warning("flood wait %ss on @%s; sleeping", e.seconds, username)
        await asyncio.sleep(min(e.seconds, 600))
        return
    except Exception as e:
        log.warning("fetch failed for @%s: %s", username, e)
        # Still tell the edge function so it advances the schedule + records the
        # error in source_health (it'll fall through to fetchSource and log a fail).
        await supa.trigger_extract(source.id, prefetched_text="")
        return

    if not text:
        log.info("@%s: no opportunity-shaped posts; pinging discover-events anyway", username)
        # Pass an empty string. The edge function will fall back to HTTP fetchSource
        # for the t.me/s/ url. If that also produces nothing, schedule advances.
        await supa.trigger_extract(source.id, prefetched_text="")
        return

    log.info("@%s: forwarding %d chars of pre-filtered posts", username, len(text))
    await supa.trigger_extract(source.id, prefetched_text=text)


async def run_once(
    client: TelegramClient,
    supa: Supa,
    *,
    limit: int,
    lookback_days: int,
    max_chars: int,
) -> int:
    sources = await supa.due_telegram_sources()
    log.info("found %d telegram sources due for run", len(sources))
    for src in sources:
        try:
            await process_source(
                client,
                supa,
                src,
                limit=limit,
                lookback_days=lookback_days,
                max_chars=max_chars,
            )
        except Exception as e:
            log.exception("unexpected failure on %s: %s", src.id, e)
        # gentle pacing between channels
        await asyncio.sleep(2)
    return len(sources)


async def main() -> None:
    api_id = int(os.environ["TG_API_ID"])
    api_hash = os.environ["TG_API_HASH"]
    string_session = os.environ["TG_STRING_SESSION"]
    supa_url = os.environ["SUPABASE_URL"]
    service_key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

    poll_interval = int(os.environ.get("POLL_INTERVAL_SEC", "300"))
    posts_per_channel = int(os.environ.get("POSTS_PER_CHANNEL", "30"))
    lookback_days = int(os.environ.get("POST_LOOKBACK_DAYS", "14"))
    max_chars = int(os.environ.get("PREFETCH_MAX_CHARS", "10000"))
    run_once_only = os.environ.get("RUN_ONCE") == "1"

    client = TelegramClient(StringSession(string_session), api_id, api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        log.error("Telethon session not authorized — regenerate with auth_session.py")
        sys.exit(2)

    me = await client.get_me()
    log.info("Telethon worker started as %s id=%s", me.username or me.first_name, me.id)

    supa = Supa(supa_url, service_key)

    try:
        if run_once_only:
            await run_once(
                client,
                supa,
                limit=posts_per_channel,
                lookback_days=lookback_days,
                max_chars=max_chars,
            )
            return

        while True:
            try:
                await run_once(
                    client,
                    supa,
                    limit=posts_per_channel,
                    lookback_days=lookback_days,
                    max_chars=max_chars,
                )
            except Exception:
                log.exception("run_once failed — sleeping then retrying")
            await asyncio.sleep(poll_interval)
    finally:
        await supa.aclose()
        await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
