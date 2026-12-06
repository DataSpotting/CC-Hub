"""Newsletter digests from the operator's PC, pulled into the article store.

The PC reads the operator's mailbox, summarises each issue with its own Ollama
and serves the results read-only. This app pulls them, as the metrics app pulls
this app's export: its own bearer token, a cursor, nothing pushed. Only derived
items cross -- title, sender, link, summary, key points, topics. The mailbox
login and the email text stay on the PC. See ``docs/email-items-contract.md``.

An email item is an ordinary ``Article`` credited to a source of type "email", so
rating, embedding and "For you" work on it unchanged. It is never scored (no
outside reliability rating exists for a newsletter) and never posted
(``curator.private``).
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.collection import SourceReport, get_state, set_state
from hub.curator.collectors.base import USER_AGENT, CollectorError
from hub.curator.config import CuratorSettings
from hub.curator.ingest import (
    MAX_SUMMARY,
    MAX_TITLE,
    IngestResult,
    normalise_url,
    plain_text,
    title_hash,
    url_hash,
)
from hub.curator.models import EMAIL_SOURCE, Article, Source, Topic
from hub.curator.timeutils import to_naive_utc, utcnow

logger = logging.getLogger(__name__)

STATE_KEY = "email_feed"
PAGE_SIZE = 50
CONNECT_SECONDS = 10.0
TIMEOUT_SECONDS = 20.0
#: A body larger than this is not a digest feed.
MAX_BODY_BYTES = 2_000_000
MAX_KEY_POINTS = 5
MAX_TEXT = 1_000

#: Never a real address, so a link-less item still has a unique, harmless url.
SYNTHETIC_HOST = "email.invalid"


@dataclass
class EmailItem:
    id: str
    seq: int
    title: str
    sender: str
    received_at: datetime | None
    link: str | None
    summary: str
    key_points: list[str]
    topics: list[str]
    primary_topic: str | None
    read_priority: int | None
    reason: str | None
    suspected_injection: bool


def _text(value, limit: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit] if isinstance(value, str) else ""


def _parse_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return to_naive_utc(datetime.fromisoformat(value.strip().replace("Z", "+00:00")))
    except ValueError:
        return None


def parse_item(raw) -> EmailItem:
    """One record from the feed. Raises ``ValueError`` saying what is wrong."""
    if not isinstance(raw, dict):
        raise ValueError("not an object")
    item_id = _text(raw.get("id"), 255)
    seq = raw.get("seq")
    title = _text(raw.get("title"), MAX_TITLE)
    sender = _text(raw.get("sender"), 200)
    # bool is an int in Python; a flag is not a position in the feed.
    if not item_id or isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ValueError("needs an id and an integer seq")
    if not title or not sender:
        raise ValueError(f"item {item_id!r} needs a title and a sender")
    summary = plain_text(raw.get("summary") if isinstance(raw.get("summary"), str) else "", MAX_SUMMARY)
    if not summary:
        raise ValueError(f"item {item_id!r} has no summary")
    points = raw.get("key_points")
    topics = raw.get("topics")
    priority = raw.get("read_priority")
    primary = _text(raw.get("primary_topic"), 100) or None
    return EmailItem(
        id=item_id,
        seq=seq,
        title=title,
        sender=sender,
        received_at=_parse_time(raw.get("received_at")),
        link=raw.get("link") if isinstance(raw.get("link"), str) else None,
        summary=summary,
        key_points=[_text(p, MAX_TEXT) for p in points[:MAX_KEY_POINTS] if _text(p, MAX_TEXT)]
        if isinstance(points, list) else [],
        topics=[_text(t, 100) for t in topics if _text(t, 100)] if isinstance(topics, list) else [],
        primary_topic=primary,
        read_priority=priority if isinstance(priority, int) and not isinstance(priority, bool)
        and 1 <= priority <= 5 else None,
        reason=_text(raw.get("reason"), MAX_TEXT) or None,
        suspected_injection=raw.get("suspected_injection") is True,
    )


def item_url(item: EmailItem) -> str:
    """The article's address: the PC's link if it is a web address, else a
    stable one that never resolves. Always unique per item."""
    url = normalise_url(item.link)
    if url:
        return url
    slug = re.sub(r"[^a-z0-9]+", "-", item.sender.lower()).strip("-") or "mail"
    return f"https://{SYNTHETIC_HOST}/{slug}/{hashlib.sha256(item.id.encode()).hexdigest()[:24]}"


def has_real_link(article: Article) -> bool:
    return not article.url.startswith(f"https://{SYNTHETIC_HOST}/")


def parse_topic_map(raw: str) -> dict[str, str]:
    """``EMAIL_TOPIC_MAP`` ("A=B, C=D") as lower-cased names; a bad pair is ignored."""
    pairs = (part.partition("=") for part in (raw or "").split(","))
    return {k.strip().lower(): v.strip().lower() for k, sep, v in pairs if sep and k.strip() and v.strip()}


def map_topic(name: str | None, by_name: dict[str, Topic], aliases: dict[str, str] | None = None) -> Topic | None:
    """The curator topic of the same name, else the one the operator mapped it to,
    else None. Never guesses: the PC's own label stays in ``Article.email_meta``."""
    key = (name or "").strip().lower()
    return by_name.get(key) or by_name.get((aliases or {}).get(key, ""))


async def _source_for(session: AsyncSession, sender: str) -> Source:
    """The source a newsletter is credited to, made on first sight. A name an
    ordinary feed already has gets " (email)", since source names are unique."""
    for name in (sender[:255], f"{sender[:244]} (email)"):
        found = await session.scalar(select(Source).where(Source.name == name))
        if found is None:
            source = Source(
                name=name, source_type=EMAIL_SOURCE, config={}, attribution=sender[:255],
            )
            session.add(source)
            await session.flush()
            return source
        if found.source_type == EMAIL_SOURCE:
            return found
    raise ValueError(f"no free source name for {sender!r}")


async def store_items(
    session: AsyncSession, items: list[EmailItem], *, now: datetime, aliases: dict[str, str] | None = None
) -> IngestResult:
    """Add new items as articles. An item already stored (by its id, else its
    address) is skipped, so a page read twice does nothing twice. Does not commit."""
    result = IngestResult()
    topics = {t.name.lower(): t for t in (await session.scalars(select(Topic))).all()}
    for item in items:
        if await session.scalar(select(Article.id).where(Article.item_ref == item.id).limit(1)):
            result.skipped += 1
            continue
        url = item_url(item)
        if await session.scalar(select(Article.id).where(Article.url_hash == url_hash(url))):
            result.skipped += 1
            continue
        source = await _source_for(session, item.sender)
        topic = map_topic(item.primary_topic, topics, aliases)
        session.add(Article(
            title=item.title,
            url=url,
            url_hash=url_hash(url),
            # Not matched against other headlines: a repeated title is still a
            # different message, and an email must never fold into a web story.
            title_hash=title_hash(item.title, "email:" + item.id),
            source_id=source.id,
            summary=item.summary,
            published_at=item.received_at,
            fetched_at=now,
            topic_id=topic.id if topic else None,
            item_ref=item.id,
            key_points=item.key_points or None,
            email_meta={
                "topics": item.topics,
                "primary_topic": item.primary_topic,
                "read_priority": item.read_priority,
                "reason": item.reason,
                "suspected_injection": item.suspected_injection,
            },
        ))
        await session.flush()
        result.stored += 1
    return result


def _headers(settings: CuratorSettings) -> dict[str, str]:
    return {"Authorization": f"Bearer {settings.email_feed_token}", "User-Agent": USER_AGENT}


def _where(settings: CuratorSettings) -> str:
    """The feed's host and port, for an error message (never the token)."""
    return httpx.URL(settings.email_feed_url).netloc.decode() or settings.email_feed_url


async def _get(client: httpx.AsyncClient, settings: CuratorSettings, path: str, params=None) -> dict:
    """One read-only request to the PC. Raises ``CollectorError`` with a reason
    the operator can act on."""
    url = settings.email_feed_url.rstrip("/") + path
    timeout = httpx.Timeout(TIMEOUT_SECONDS, connect=CONNECT_SECONDS)
    try:
        # No redirects: a feed that sends us elsewhere is not the feed.
        response = await client.get(
            url, params=params, headers=_headers(settings), timeout=timeout, follow_redirects=False
        )
    except httpx.ConnectTimeout:
        # Nothing answered at all: the PC is off or asleep, or a firewall drops the call.
        raise CollectorError(
            f"The PC did not answer at {_where(settings)} within {CONNECT_SECONDS:g} seconds "
            "(it is off or asleep, or something is dropping the connection)."
        ) from None
    except httpx.TimeoutException:
        raise CollectorError(
            f"The feed at {_where(settings)} accepted the call but did not reply in "
            f"{TIMEOUT_SECONDS:g} seconds (it may be busy)."
        ) from None
    except httpx.ConnectError:
        raise CollectorError(
            f"Nothing is listening at {_where(settings)}: the feed is not running "
            "(or the PC is not on the network)."
        ) from None
    except httpx.HTTPError as exc:
        raise CollectorError(f"The PC could not be reached: {exc.__class__.__name__}") from None
    if response.status_code in (401, 403):
        raise CollectorError("The PC refused the token (EMAIL_FEED_TOKEN does not match).")
    if response.status_code == 503:
        raise CollectorError("The PC's feed is switched off (no token set there).")
    if response.status_code != 200:
        raise CollectorError(f"The PC's feed answered {response.status_code}.")
    if len(response.content) > MAX_BODY_BYTES:
        raise CollectorError("The PC's feed sent more than a digest feed should.")
    try:
        body = response.json()
    except ValueError:
        raise CollectorError("The PC's feed did not send JSON.") from None
    if not isinstance(body, dict):
        raise CollectorError("The PC's feed sent an unexpected shape.")
    return body


async def collect_email(
    session: AsyncSession,
    client: httpx.AsyncClient,
    settings: CuratorSettings,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> SourceReport | None:
    """Pull new digests. None when the feed is not set up; otherwise a report,
    with ``error`` set (and the cursor unmoved) if the PC could not be read.

    The cursor moves only past items that were committed, so a crash re-reads a
    page, and storing is idempotent.
    """
    if not settings.email_feed_url.strip():
        return None
    now = now or utcnow()
    report = SourceReport(name="Email digests")
    state = await get_state(session, STATE_KEY)
    after = int(state.get("after", 0))
    skipped_bad = 0
    aliases = parse_topic_map(settings.email_topic_map)
    try:
        ping = await _get(client, settings, "/ping")
        latest = ping.get("latest_seq")
        if isinstance(latest, int) and not isinstance(latest, bool) and latest < after:
            # The PC's file was rebuilt. Silently starting over would store
            # everything twice, and carrying on would never see anything new.
            raise CollectorError(
                f"The PC's feed restarted (its latest is {latest}, ours is {after}); cursor kept. "
                "Run `python -m hub.curator email --reset-cursor` once to start over."
            )
        for _ in range(max(settings.email_max_pages, 1)):
            page = await _get(client, settings, "/items", {"after": after, "limit": PAGE_SIZE})
            raw_items = page.get("items")
            if not isinstance(raw_items, list):
                raise CollectorError("The PC's feed sent an unexpected shape.")
            parsed: list[EmailItem] = []
            for raw in raw_items:
                try:
                    parsed.append(parse_item(raw))
                except ValueError as exc:
                    skipped_bad += 1
                    logger.warning("Skipped an email item: %s", exc)
            report.fetched += len(parsed)
            highest = max((i.seq for i in parsed), default=after)
            bad_seqs = [r.get("seq") for r in raw_items if isinstance(r, dict) and isinstance(r.get("seq"), int)]
            highest = max([highest, *bad_seqs])
            if not dry_run:
                stored = await store_items(session, parsed, now=now, aliases=aliases)
                report.result.stored += stored.stored
                report.result.skipped += stored.skipped
                after = max(after, highest)
                await set_state(session, STATE_KEY, {**state, "after": after})
                await session.commit()
            else:
                after = max(after, highest)
            if not page.get("more") or not raw_items:
                break
    except CollectorError as exc:
        report.error = str(exc)
        if not dry_run:
            await session.rollback()
    report.result.skipped += skipped_bad
    if not dry_run:
        state = await get_state(session, STATE_KEY)
        await set_state(session, STATE_KEY, {
            **state,
            "at": now.isoformat(),
            "error": report.error,
            "stored": report.result.stored,
            "skipped_invalid": skipped_bad,
        })
        await session.commit()
    return report


async def reset_cursor(session: AsyncSession) -> None:
    state = await get_state(session, STATE_KEY)
    await set_state(session, STATE_KEY, {**state, "after": 0})
    await session.commit()
