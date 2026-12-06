"""Pull the posting app's readings into the metrics database.

Idempotent by construction, so a run that dies half-way or runs twice does no
harm: posts and follower days are upserts, and an engagement reading carries
``source_ref`` ('posting:engagement:<id>'), which is unique. Every page is
stored in one transaction together with its cursor, so the cursor never runs
ahead of the data.

Mapping decisions:
- One ``account`` per platform ('posting:<platform>'): the posting app has one
  account per platform and no id for it.
- ``content_item.post_ref`` is the posting app's ``published_posts.id``.
- Engagement is ``basis = 'cumulative'`` with a ``checkpoint``, never a daily
  figure. replies -> comments, reposts -> reposts (``shares`` stays for
  platforms that call it that). NULL stays NULL.
- Comments go in ``content_comment`` against their post, upserted, with a recent window read
  again (``comments_reread_days``) because a comment is read again at each checkpoint.
- What only the analysis pages need (kind of post, Threads topic, subject, photos,
  the scheduled post id) goes in ``posting_item``, one row per post.
- A/B tests (``ab_test`` and its rows) are read whole every run and each replaced: a test
  gains posts, closes or is left out after it is made. One the posting app no longer lists
  was deleted there and is deleted here, but only after a listing that finished.
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .config import Settings
from .posting_client import PostingClient, PostingError

log = logging.getLogger(__name__)

SOURCE = "posting"
#: pull_cursor stream whose updated_at is when a pull last finished every stream.
COMPLETE = "complete"
KIND = {"thread": "thread", "news_link": "article"}


#: A YouTube video address: youtu.be/<id>, youtube.com/watch?v=<id> (any order of parameters),
#: /shorts/<id>, /live/<id>, /embed/<id>, on www., m. or music. hosts. Ids are 11 characters.
_YOUTUBE = re.compile(
    r"(?:https?://)?(?:www\.|m\.|music\.)?(?:youtu\.be/|youtube\.com/(?:shorts/|live/|embed/|watch\?(?:[^\s#]*?&)?v=))"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])", re.IGNORECASE)


def youtube_ids(texts: list[str]) -> list[str]:
    """The YouTube video ids in these addresses and texts, once each, in order."""
    return list(dict.fromkeys(m.group(1) for t in texts if isinstance(t, str) for m in _YOUTUBE.finditer(t)))


@dataclass
class Report:
    posts: int = 0
    readings: int = 0
    follower_days: int = 0
    comments: int = 0
    tests: int = 0
    #: Why a stream stopped early, by stream; the cursor stays where it got to.
    stopped: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.stopped


def utc(value: str | None) -> datetime | None:
    """ISO 8601 with an offset -> naive UTC, which is how every table here stores time."""
    if not value:
        return None
    when = datetime.fromisoformat(value)
    return when.astimezone(UTC).replace(tzinfo=None) if when.tzinfo else when


class Puller:
    def __init__(self, engine: AsyncEngine, client: PostingClient, settings: Settings, *, now: datetime | None = None):
        self.engine, self.client, self.settings = engine, client, settings
        self.now = now or datetime.now(UTC).replace(tzinfo=None)
        self._accounts: dict[str, int] = {}
        self._source_id = 0

    # ---- bookkeeping ----------------------------------------------------

    async def _source(self, conn: AsyncConnection, name: str, kind: str) -> int:
        row = (await conn.execute(text("SELECT id FROM source WHERE name = :n"), {"n": name})).first()
        if row:
            return row[0]
        return (await conn.execute(text("INSERT INTO source (name, kind) VALUES (:n, :k) RETURNING id"), {"n": name, "k": kind})).scalar_one()

    async def _account(self, conn: AsyncConnection, platform: str) -> int:
        if platform in self._accounts:
            return self._accounts[platform]
        source_id = await self._source(conn, platform, "social")
        key = {"s": source_id, "e": f"posting:{platform}"}
        row = (await conn.execute(text("SELECT id FROM account WHERE source_id = :s AND external_id = :e"), key)).first()
        account_id = row[0] if row else (
            await conn.execute(text("INSERT INTO account (source_id, external_id) VALUES (:s, :e) RETURNING id"), key)
        ).scalar_one()
        self._accounts[platform] = account_id
        return account_id

    async def _cursor(self, conn: AsyncConnection, stream: str) -> int:
        row = (await conn.execute(
            text("SELECT after_id FROM pull_cursor WHERE source_id = :s AND stream = :t"),
            {"s": self._source_id, "t": stream},
        )).first()
        return row[0] if row else 0

    async def _save_cursor(self, conn: AsyncConnection, stream: str, after_id: int) -> None:
        await conn.execute(
            text(
                "INSERT INTO pull_cursor (source_id, stream, after_id, updated_at) VALUES (:s, :t, :a, :now) "
                "ON CONFLICT (source_id, stream) DO UPDATE SET after_id = GREATEST(pull_cursor.after_id, :a), updated_at = :now"
            ),
            {"s": self._source_id, "t": stream, "a": after_id, "now": self.now},
        )

    # ---- one run --------------------------------------------------------

    async def run(self) -> Report:
        report = Report()
        async with self.engine.begin() as conn:
            self._source_id = await self._source(conn, SOURCE, "app")
        # Posts first: a reading is stored against the post it belongs to.
        for stream, step in (("posts", self._posts), ("engagement", self._engagement), ("followers", self._followers),
                             ("comments", self._comments), ("tests", self._tests)):
            run_id = await self._start_run(stream)
            error = None
            try:
                await step(report)
            except PostingError as exc:
                error = str(exc)
                report.stopped[stream] = error
                log.warning("Pulling %s stopped: %s", stream, error)
            except Exception as exc:  # leave a trace in the run row, then let it show
                await self._finish_run(run_id, f"{exc.__class__.__name__}: {exc}")
                raise
            await self._finish_run(run_id, error or report.stopped.get(stream))
            if stream == "posts" and error:
                break  # readings cannot be stored without their posts
        if report.ok:
            async with self.engine.begin() as conn:
                await self._save_cursor(conn, COMPLETE, 0)
        return report

    async def _start_run(self, stream: str) -> int:
        async with self.engine.begin() as conn:
            return (await conn.execute(
                text("INSERT INTO reading_run (source_id, batch_key, started_at) VALUES (:s, :k, :now) RETURNING id"),
                {"s": self._source_id, "k": f"{stream}:{self.now.isoformat()}:{uuid.uuid4().hex[:8]}", "now": self.now},
            )).scalar_one()

    async def _finish_run(self, run_id: int, error: str | None) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(
                text("UPDATE reading_run SET finished_at = :now, status = :st, error = :err WHERE id = :id"),
                {"now": datetime.now(UTC).replace(tzinfo=None), "st": "error" if error else "ok", "err": error, "id": run_id},
            )

    # ---- posts ----------------------------------------------------------

    async def _posts(self, report: Report) -> None:
        async with self.engine.connect() as conn:
            after = await self._cursor(conn, "posts")
        # New posts by cursor, then a recent window again to catch a post that
        # has since been removed.
        since = (self.now - timedelta(days=self.settings.posting_reread_days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        for after_id, window, remember in ((after, None, True), (0, since, False)):
            async for page in self.client.pages("posts", after_id=after_id, since=window):
                async with self.engine.begin() as conn:
                    for item in page["items"]:
                        await self._post(conn, item)
                    if remember and page["items"]:
                        await self._save_cursor(conn, "posts", page["next_after_id"])
                report.posts += len(page["items"])

    async def _post(self, conn: AsyncConnection, p: dict[str, Any]) -> None:
        account_id = await self._account(conn, p["platform"])
        # The platform's id is the key; one the posting app never got falls back
        # to its own row id so the post is still kept.
        external_id = p["external_id"] or f"posting-id:{p['id']}"
        await conn.execute(
            text(
                "INSERT INTO content_item (account_id, kind, external_id, url, published_at, post_ref, availability, origin) "
                "VALUES (:a, :kind, :ext, :url, :at, :ref, :avail, :origin) "
                "ON CONFLICT (account_id, external_id) DO UPDATE SET kind = :kind, url = :url, published_at = :at, "
                "post_ref = :ref, availability = :avail, origin = :origin"
            ),
            {
                "a": account_id, "kind": KIND.get(p.get("kind"), "post"), "ext": external_id, "url": p.get("permalink"),
                "at": utc(p.get("posted_at")), "ref": str(p["id"]),
                "avail": "removed" if p.get("status") == "removed" else "public", "origin": p.get("origin") or "system",
            },
        )
        item_id = (await conn.execute(
            text("SELECT id FROM content_item WHERE account_id = :a AND external_id = :e"), {"a": account_id, "e": external_id}
        )).scalar_one()
        # What the analysis pages need beyond the shared columns. Fields an older posting app
        # does not send stay NULL.
        detail = {
            "i": item_id, "ct": (p.get("content_type") or None) and p["content_type"][:30],
            "kk": (p.get("kind") or None) and str(p["kind"])[:30],
            "kl": (p.get("kind_label") or None) and str(p["kind_label"])[:60],
            "tp": (p.get("topic") or None) and str(p["topic"])[:100],
            "af": (p.get("author_field") or None) and str(p["author_field"])[:40],
            "ic": p.get("image_count"), "sp": p.get("scheduled_post_id"),
            "an": (p.get("author_name") or None) and str(p["author_name"])[:200],
            "cp": (p.get("card_preset") or None) and str(p["card_preset"])[:20],
            "cth": (p.get("card_theme") or None) and str(p["card_theme"])[:20],
            "cl": (p.get("card_layout") or None) and str(p["card_layout"])[:30],
            "lc": p.get("link_count") if isinstance(p.get("link_count"), int) and p["link_count"] >= 0 else None,
            "lp": (p.get("link_placement") or None) and str(p["link_placement"])[:20],
            "ns": (p.get("news_source") or None) and str(p["news_source"])[:255],
        }
        await conn.execute(
            text(
                "INSERT INTO posting_item (content_item_id, content_type, kind_key, kind_label, topic, author_field, "
                "image_count, scheduled_post_id, author_name, card_preset, card_theme, card_layout, link_count, link_placement, news_source) "
                "VALUES (:i, :ct, :kk, :kl, :tp, :af, :ic, :sp, :an, :cp, :cth, :cl, :lc, :lp, :ns) "
                "ON CONFLICT (content_item_id) DO UPDATE SET content_type = :ct, kind_key = :kk, kind_label = :kl, topic = :tp, "
                "author_field = :af, image_count = :ic, scheduled_post_id = :sp, author_name = :an, card_preset = :cp, "
                "card_theme = :cth, card_layout = :cl, link_count = :lc, link_placement = :lp, news_source = :ns"
            ),
            detail,
        )
        # The YouTube videos it linked to: replaced on every read, so an edited post keeps no stale link.
        await conn.execute(text("DELETE FROM posting_video_link WHERE content_item_id = :i"), {"i": item_id})
        for video in youtube_ids([*(p.get("link_urls") or []), p.get("text") or ""]):
            await conn.execute(text("INSERT INTO posting_video_link (content_item_id, video_id) VALUES (:i, :v)"),
                               {"i": item_id, "v": video})
        body = p.get("text")
        if body:
            await conn.execute(
                text(
                    "INSERT INTO content_text (content_item_id, kind, body, body_hash, fetched_at) "
                    "VALUES (:i, 'sent', :b, :h, :now) ON CONFLICT DO NOTHING"
                ),
                {"i": item_id, "b": body, "h": hashlib.sha256(body.encode()).hexdigest(), "now": self.now},
            )

    # ---- engagement -----------------------------------------------------

    async def _engagement(self, report: Report) -> None:
        async with self.engine.connect() as conn:
            after = await self._cursor(conn, "engagement")
        async for page in self.client.pages("engagement", after_id=after):
            async with self.engine.begin() as conn:
                last = after
                for reading in page["items"]:
                    if not await self._reading(conn, reading):
                        # Its post has not arrived; stop here so the cursor
                        # stays behind it and it is tried again next run.
                        report.stopped["engagement"] = f"reading {reading['id']} is for post {reading['published_post_id']}, which has not been pulled"
                        if last > after:
                            await self._save_cursor(conn, "engagement", last)
                        return
                    last = reading["id"]
                    report.readings += 1
                if page["items"]:
                    await self._save_cursor(conn, "engagement", page["next_after_id"])
                    after = page["next_after_id"]

    async def _reading(self, conn: AsyncConnection, r: dict[str, Any]) -> bool:
        account_id = await self._account(conn, r["platform"])
        item = (await conn.execute(
            text("SELECT id FROM content_item WHERE account_id = :a AND post_ref = :r"),
            {"a": account_id, "r": str(r["published_post_id"])},
        )).first()
        if item is None:
            return False
        head = r.get("head") if isinstance(r.get("head"), dict) else {}
        await conn.execute(
            text(
                "INSERT INTO item_snapshot (content_item_id, taken_at, basis, checkpoint, source_ref, views, likes, comments, "
                "reposts, quotes, saves, reach, thread_posts, thread_read, own_replies, "
                "head_likes, head_reposts, head_comments, head_quotes, head_saves) "
                "VALUES (:i, :at, 'cumulative', :cp, :ref, :views, :likes, :replies, :reposts, :quotes, :saves, :reach, :tp, :tr, :own, "
                ":hl, :hr, :hc, :hq, :hs) "
                # A reading never changes once taken; only what older pulls did not keep (reach, a
                # thread's opening post) is filled in when it is read again.
                "ON CONFLICT (source_ref) DO UPDATE SET reach = COALESCE(:reach, item_snapshot.reach), head_likes = COALESCE(:hl, item_snapshot.head_likes), "
                "head_reposts = COALESCE(:hr, item_snapshot.head_reposts), head_comments = COALESCE(:hc, item_snapshot.head_comments), "
                "head_quotes = COALESCE(:hq, item_snapshot.head_quotes), head_saves = COALESCE(:hs, item_snapshot.head_saves)"
            ),
            {
                "hl": head.get("likes"), "hr": head.get("reposts"), "hc": head.get("replies"),
                "hq": head.get("quotes"), "hs": head.get("saves"),
                "i": item[0], "at": utc(r["fetched_at"]), "cp": r.get("checkpoint"), "ref": f"posting:engagement:{r['id']}",
                "views": r.get("views"), "likes": r.get("likes"), "replies": r.get("replies"), "reposts": r.get("reposts"),
                "quotes": r.get("quotes"), "saves": r.get("saves"), "reach": r.get("reach"), "tp": r.get("thread_posts"),
                "tr": r.get("thread_read"), "own": r.get("own_replies"),
            },
        )
        return True

    # ---- followers ------------------------------------------------------

    async def _followers(self, report: Report) -> None:
        async with self.engine.connect() as conn:
            after = await self._cursor(conn, "followers")
        since = (self.now - timedelta(days=self.settings.followers_reread_days)).date().isoformat()
        for after_id, window, remember in ((after, None, True), (0, since, False)):
            async for page in self.client.pages("followers", after_id=after_id, since=window):
                async with self.engine.begin() as conn:
                    for f in page["items"]:
                        account_id = await self._account(conn, f["platform"])
                        await conn.execute(
                            text(
                                "INSERT INTO account_snapshot (account_id, taken_at, reading_date, followers) "
                                "VALUES (:a, :at, :d, :n) ON CONFLICT (account_id, reading_date) DO UPDATE SET followers = :n, taken_at = :at"
                            ),
                            {"a": account_id, "at": utc(f["taken_at"]), "d": date.fromisoformat(f["day"]), "n": f["followers"]},
                        )
                    if remember and page["items"]:
                        await self._save_cursor(conn, "followers", page["next_after_id"])
                report.follower_days += len(page["items"])

    # ---- comments -------------------------------------------------------

    async def _comments(self, report: Report) -> None:
        """New comments by cursor, then the last ``comments_reread_days`` of reads again (likes and
        edits arrive with each checkpoint). A posting app too old to have the route answers 404:
        that is "not there yet", not a failure that would repeat the pull hourly."""
        async with self.engine.connect() as conn:
            after = await self._cursor(conn, "comments")
        since = (self.now - timedelta(days=self.settings.comments_reread_days)).strftime("%Y-%m-%dT%H:%M:%S+00:00")
        try:
            for after_id, window, remember in ((after, None, True), (0, since, False)):
                async for page in self.client.pages("comments", after_id=after_id, since=window):
                    async with self.engine.begin() as conn:
                        last = after_id
                        for c in page["items"]:
                            if not await self._comment(conn, c):
                                report.stopped["comments"] = (f"comment {c['id']} is under post {c.get('published_post_id')}, "
                                                              "which has not been pulled")
                                if remember and last > after_id:
                                    await self._save_cursor(conn, "comments", last)
                                return
                            last = c["id"]
                            report.comments += int(remember)  # new ones; the window only refreshes
                        if remember and page["items"]:
                            await self._save_cursor(conn, "comments", page["next_after_id"])
        except PostingError as exc:
            if exc.status == 404:
                log.info("The posting app has no comments export yet; skipped")
                return
            raise

    async def _comment(self, conn: AsyncConnection, c: dict[str, Any]) -> bool:
        if c.get("published_post_id") is None:
            return True  # its post was deleted in the posting app: nothing to hang it on
        account_id = await self._account(conn, c["platform"])
        item = (await conn.execute(
            text("SELECT id FROM content_item WHERE account_id = :a AND post_ref = :r"),
            {"a": account_id, "r": str(c["published_post_id"])},
        )).first()
        if item is None:
            return False
        await store_comment(conn, item[0], {
            "ext": str(c["external_id"])[:255], "parent": (c.get("parent_external_id") or None) and str(c["parent_external_id"])[:255],
            "handle": (c.get("author_handle") or None) and str(c["author_handle"])[:255],
            "name": (c.get("author_name") or None) and str(c["author_name"])[:255], "body": c.get("text"),
            "at": utc(c.get("posted_at")), "likes": c.get("likes") if isinstance(c.get("likes"), int) else None,
            "own": bool(c.get("own")), "fetched": utc(c.get("fetched_at")) or self.now,
        })
        return True


    # ---- A/B tests ------------------------------------------------------

    async def _tests(self, report: Report) -> None:
        """Every test, each run. A posting app without the route answers 404: "not there yet"."""
        seen: set[int] = set()
        try:
            async for page in self.client.pages("tests", after_id=0):
                async with self.engine.begin() as conn:
                    for t in page["items"]:
                        await store_test(conn, t, self.now)
                        seen.add(int(t["id"]))
                report.tests += len(page["items"])
        except PostingError as exc:
            if exc.status == 404:
                log.info("The posting app has no A/B tests export yet; skipped")
                return
            raise
        # The listing finished, so a test missing from it was deleted in the posting app.
        async with self.engine.begin() as conn:
            if seen:
                await conn.execute(text("DELETE FROM ab_test WHERE id NOT IN :ids").bindparams(
                    bindparam("ids", expanding=True)), {"ids": sorted(seen)})
            else:
                await conn.execute(text("DELETE FROM ab_test"))


def _short(value: Any, size: int) -> str | None:
    return (str(value)[:size] or None) if value not in (None, "") else None


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def store_test(conn: AsyncConnection, t: dict[str, Any], now: datetime) -> None:
    """One test and everything under it, replacing what was stored (the child rows cascade)."""
    test_id = int(t["id"])
    await conn.execute(text("DELETE FROM ab_test WHERE id = :id"), {"id": test_id})
    verdict = t.get("verdict") if isinstance(t.get("verdict"), dict) else {}
    await conn.execute(text(
        "INSERT INTO ab_test (id, name, change_kind, expectation, status, excluded, excluded_reason, source, verdict_note, "
        "created_at, closed_at, pulled_at) VALUES (:id, :name, :kind, :exp, :status, :ex, :why, :src, :note, :made, :closed, :now)"),
        {"id": test_id, "name": _short(t.get("name"), 200) or f"Test {test_id}", "kind": _short(t.get("change_kind"), 30) or "other",
         "exp": t.get("expectation") or None, "status": _short(t.get("status"), 20) or "open", "ex": bool(t.get("excluded")),
         "why": _short(t.get("excluded_reason"), 300), "src": _short(t.get("source"), 20), "note": _short(verdict.get("note"), 300),
         "made": utc(t.get("created_at")), "closed": utc(t.get("closed_at")), "now": now})
    for v in t.get("variants") or []:
        label = _short(v.get("label"), 5)
        if not label:
            continue
        await conn.execute(text(
            "INSERT INTO ab_test_variant (test_id, label, description, waiting) VALUES (:t, :l, :d, :w)"),
            {"t": test_id, "l": label, "d": _short(v.get("description"), 300), "w": len(v.get("waiting_scheduled_post_ids") or [])})
        for post_id in dict.fromkeys(v.get("published_post_ids") or []):
            await conn.execute(text("INSERT INTO ab_test_member (test_id, label, post_ref) VALUES (:t, :l, :r) ON CONFLICT DO NOTHING"),
                               {"t": test_id, "l": label, "r": str(post_id)})
    results = list(verdict.get("platforms") or [])
    if isinstance(verdict.get("total"), dict):
        results.append(verdict["total"])
    for r in results:
        platform = _short(r.get("platform"), 50)
        if not platform:
            continue
        await conn.execute(text(
            "INSERT INTO ab_test_result (test_id, platform, checkpoint, per_follower, winner, margin_pct) "
            "VALUES (:t, :p, :cp, :pf, :w, :m)"),
            {"t": test_id, "p": platform, "cp": _int(r.get("checkpoint")), "pf": bool(r.get("per_follower")),
             "w": _short(r.get("winner"), 5), "m": _int(r.get("margin_pct"))})
        for v in r.get("variants") or []:
            label = _short(v.get("label"), 5)
            if not label:
                continue
            per_1k = v.get("per_1k")
            await conn.execute(text(
                "INSERT INTO ab_test_result_variant (test_id, platform, label, interactions, followers, per_1k, views, comments) "
                "VALUES (:t, :p, :l, :i, :f, :r, :v, :c)"),
                {"t": test_id, "p": platform, "l": label, "i": _int(v.get("interactions")), "f": _int(v.get("followers")),
                 "r": round(float(per_1k), 2) if isinstance(per_1k, int | float) and not isinstance(per_1k, bool) else None,
                 "v": _int(v.get("views")), "c": _int(v.get("comments"))})


async def store_comment(conn: AsyncConnection, item_id: int, v: dict[str, Any]) -> None:
    """One comment, upserted by its item and its platform's id (the posting pull and YouTube's)."""
    await conn.execute(text(
        "INSERT INTO content_comment (content_item_id, external_id, parent_external_id, author_handle, author_name, body, "
        "published_at, likes, is_owner, fetched_at) VALUES (:i, :ext, :parent, :handle, :name, :body, :at, :likes, :own, :fetched) "
        "ON CONFLICT (content_item_id, external_id) DO UPDATE SET parent_external_id = :parent, author_handle = :handle, author_name = :name, body = :body, "
        "published_at = :at, likes = :likes, is_owner = :own, fetched_at = :fetched"), {"i": item_id, **v})

