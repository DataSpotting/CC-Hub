"""Shows: which of the channel's shows a video belongs to, set on the Shows page.

Like eras, a label applied when a page is drawn: no reading refers to a show, and changing one
changes no data. A video's show comes from, in order:

1. **A hashtag in its description** (the show's own, such as ``#PraxisRun``). Where several shows'
   hashtags are in one description, the rarest across the channel wins: a tag on every video (the
   channel's own name, say) describes nothing, while a show's tag is on that show's videos only.
2. **A playlist** marked as the show's. Several such playlists for one video: the show with the
   fewest videos by playlist, for the same reason.

Descriptions are already stored (``content_text``, kind ``description``) and playlists are read
every pull, so a change on this page shows at once, for every video.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

MAX_NAME, MAX_TAG = 100, 100
_TAG = re.compile(r"#(\w+)", re.UNICODE)


@dataclass(frozen=True)
class Show:
    id: int
    name: str
    hashtag: str | None  # stored without the "#", compared case-insensitively


def tags_in(description: str | None) -> set[str]:
    """The hashtags in a description, lower case, without the "#"."""
    return {t.lower() for t in _TAG.findall(description or "")}


def clean_tag(value: str | None) -> str | None:
    """What the operator typed, as stored: no "#", no spaces; None when blank."""
    value = (value or "").strip().lstrip("#").strip()
    return value or None


def problems(name: str, hashtag: str | None, others: list[Show], editing: int | None = None) -> list[str]:
    out = []
    if not name.strip():
        out.append("Give the show a name.")
    elif len(name.strip()) > MAX_NAME:
        out.append(f"The name is longer than {MAX_NAME} characters.")
    elif any(o.id != editing and o.name.lower() == name.strip().lower() for o in others):
        out.append(f"There is already a show called “{name.strip()}”.")
    if hashtag is not None:
        if not re.fullmatch(r"\w+", hashtag, re.UNICODE) or len(hashtag) > MAX_TAG:
            out.append("A hashtag is one word of letters, digits or _ (the “#” is optional).")
        elif any(o.id != editing and (o.hashtag or "").lower() == hashtag.lower() for o in others):
            out.append(f"#{hashtag} already belongs to another show.")
    return out


def assign(shows: list[Show], descriptions: dict[int, str | None], playlists: dict[int, set[int]]) -> dict[int, Show]:
    """Each video's show, by content_item id; a video with none is left out.

    ``descriptions``: video -> its latest description; ``playlists``: video -> the shows whose
    playlists it is in."""
    by_tag = {s.hashtag.lower(): s for s in shows if s.hashtag}
    tagged = {item: [by_tag[t] for t in tags_in(d) if t in by_tag] for item, d in descriptions.items()}
    tag_count = Counter(s.id for found in tagged.values() for s in found)
    by_id = {s.id: s for s in shows}
    list_count = Counter(sid for found in playlists.values() for sid in found)
    out: dict[int, Show] = {}
    for item in set(descriptions) | set(playlists):
        if found := tagged.get(item):
            out[item] = min(found, key=lambda s: (tag_count[s.id], s.id))
        elif found_ids := [sid for sid in playlists.get(item, ()) if sid in by_id]:
            out[item] = by_id[min(found_ids, key=lambda sid: (list_count[sid], sid))]
    return out


async def all_shows(conn: AsyncConnection) -> list[Show]:
    rows = await conn.execute(text("SELECT id, name, hashtag FROM youtube_show ORDER BY name"))
    return [Show(r.id, r.name, r.hashtag) for r in rows]


async def video_shows(conn: AsyncConnection, account_id: int) -> dict[int, Show]:
    """Every video's show, by content_item id, as the rules above give it now."""
    shows = await all_shows(conn)
    if not shows:
        return {}
    rows = await conn.execute(text(
        "SELECT t.content_item_id, t.body FROM content_text t JOIN content_item c ON c.id = t.content_item_id "
        "JOIN (SELECT content_item_id, MAX(fetched_at) f FROM content_text WHERE kind = 'description' GROUP BY content_item_id) m "
        "  ON m.content_item_id = t.content_item_id AND m.f = t.fetched_at "
        "WHERE t.kind = 'description' AND c.account_id = :a"), {"a": account_id})
    descriptions = {r.content_item_id: r.body for r in rows}
    playlists: dict[int, set[int]] = {}
    for r in await conn.execute(text(
            "SELECT i.content_item_id, p.show_id FROM youtube_playlist_item i JOIN youtube_playlist p ON p.id = i.playlist_id "
            "WHERE p.show_id IS NOT NULL AND p.account_id = :a"), {"a": account_id}):
        playlists.setdefault(r.content_item_id, set()).add(r.show_id)
    return assign(shows, descriptions, playlists)


async def playlists(conn: AsyncConnection, account_id: int) -> list:
    return (await conn.execute(text(
        "SELECT p.id, p.title, p.item_count, p.show_id, "
        "  (SELECT COUNT(*) FROM youtube_playlist_item i WHERE i.playlist_id = p.id) videos "
        "FROM youtube_playlist p WHERE p.account_id = :a ORDER BY p.title NULLS FIRST"), {"a": account_id})).all()


async def description_tags(conn: AsyncConnection, account_id: int, limit: int = 30) -> list[tuple[str, int]]:
    """The hashtags most used in the channel's descriptions, with how many videos carry each: what
    the page offers when choosing a show's hashtag."""
    rows = await conn.execute(text(
        "SELECT t.content_item_id, t.body FROM content_text t JOIN content_item c ON c.id = t.content_item_id "
        "WHERE t.kind = 'description' AND c.account_id = :a"), {"a": account_id})
    seen: dict[int, set[str]] = {}
    for r in rows:
        seen.setdefault(r.content_item_id, set()).update(tags_in(r.body))
    counts = Counter(t for tags in seen.values() for t in tags)
    return counts.most_common(limit)


async def save(conn: AsyncConnection, name: str, hashtag: str | None, playlist_ids: list[str], now: datetime,
               editing: int | None = None) -> int:
    values = {"n": name.strip(), "h": hashtag, "t": now}
    if editing is None:
        show_id = (await conn.execute(text("INSERT INTO youtube_show (name, hashtag, updated_at) VALUES (:n, :h, :t) RETURNING id"),
                                      values)).scalar_one()
    else:
        show_id = editing
        await conn.execute(text("UPDATE youtube_show SET name = :n, hashtag = :h, updated_at = :t WHERE id = :id"),
                           {**values, "id": editing})
    # This show's playlists are exactly the ones ticked; a ticked playlist moves here from any other show.
    await conn.execute(text("UPDATE youtube_playlist SET show_id = NULL WHERE show_id = :s"), {"s": show_id})
    for playlist_id in playlist_ids:
        await conn.execute(text("UPDATE youtube_playlist SET show_id = :s WHERE id = :p"), {"s": show_id, "p": playlist_id})
    return show_id


async def delete(conn: AsyncConnection, show_id: int) -> None:
    await conn.execute(text("DELETE FROM youtube_show WHERE id = :id"), {"id": show_id})
