"""Pull the curator's context for each post into ``curator_post``.

Every post is read again on every pull (there are hundreds, not thousands): a rating can be given
or changed long after the post went out, and a re-read is an upsert. Rows are keyed by the posting
app's scheduled post id (the curator's ``droplet_post_id``), which joins them to the posting app's
posts through ``posting_item.scheduled_post_id``. A post the curator no longer lists (its story was
pruned) keeps its last row: what was known stays known.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from .curator_client import CuratorClient, CuratorError
from .puller import COMPLETE, utc

log = logging.getLogger(__name__)
SOURCE = "curator"


@dataclass
class CuratorReport:
    posts: int = 0
    stopped: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.stopped


def _small(value: Any, low: int, high: int) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high else None


def _num(value: Any, places: int) -> float | None:
    return round(float(value), places) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _text(value: Any, width: int) -> str | None:
    return str(value).strip()[:width] or None if value not in (None, "") else None


class CuratorPuller:
    def __init__(self, engine: AsyncEngine, client: CuratorClient, *, now: datetime | None = None):
        self.engine, self.client = engine, client
        self.now = now or datetime.now(UTC).replace(tzinfo=None)

    async def run(self) -> CuratorReport:
        report = CuratorReport()
        async with self.engine.begin() as conn:
            source_id = (await conn.execute(text("SELECT id FROM source WHERE name = :n"), {"n": SOURCE})).scalar_one()
            run_id = (await conn.execute(text("INSERT INTO reading_run (source_id, batch_key, started_at) VALUES (:s, :k, :now) RETURNING id"),
                                         {"s": source_id, "k": f"posts:{self.now.isoformat()}:{uuid.uuid4().hex[:8]}",
                                          "now": self.now})).scalar_one()
        error = None
        try:
            async for page in self.client.pages("posts"):
                async with self.engine.begin() as conn:
                    for item in page["items"]:
                        if isinstance(item.get("droplet_post_id"), int):
                            await self._post(conn, item)
                            report.posts += 1
        except CuratorError as exc:
            error = str(exc)
            report.stopped["posts"] = error
            log.warning("Pulling the curator stopped: %s", error)
        async with self.engine.begin() as conn:
            await conn.execute(text("UPDATE reading_run SET finished_at = :now, status = :st, error = :err WHERE id = :id"),
                               {"now": datetime.now(UTC).replace(tzinfo=None), "st": "error" if error else "ok",
                                "err": error, "id": run_id})
            if report.ok:
                await conn.execute(text(
                    "INSERT INTO pull_cursor (source_id, stream, after_id, updated_at) VALUES (:s, :t, 0, :now) "
                    "ON CONFLICT (source_id, stream) DO UPDATE SET updated_at = :now"), {"s": source_id, "t": COMPLETE, "now": self.now})
        return report

    async def _post(self, conn, p: dict[str, Any]) -> None:
        rating = p.get("rating") if isinstance(p.get("rating"), dict) else {}
        values = {
            "sp": p["droplet_post_id"], "cp": p.get("id") or 0, "kind": _text(p.get("kind"), 20),
            "topic": _text(p.get("story_topic"), 255), "outlet": _text(p.get("outlet"), 255),
            "band": _text(p.get("outlet_band"), 30), "rel": _num(p.get("outlet_reliability"), 4),
            "lean": _text(p.get("outlet_lean"), 60), "lean_s": _num(p.get("outlet_lean_score"), 3),
            "score": _num(p.get("score"), 2), "relev": _small(p.get("relevance"), 1, 5),
            "trend": _num(p.get("trend_boost"), 3), "shelf": _text(p.get("shelf_life"), 10),
            "hours": _num(p.get("hours_to_post"), 2), "edited": p["edited"] if isinstance(p.get("edited"), bool) else None,
            "model": _text(p.get("model_version"), 100), "interest": _small(rating.get("interest"), 1, 5),
            "fact": _small(rating.get("factuality"), 1, 5), "rated": utc(rating.get("rated_at")), "now": self.now,
        }
        columns = ("scheduled_post_id", "curator_post_id", "kind", "story_topic", "outlet", "outlet_band", "outlet_reliability",
                   "outlet_lean", "outlet_lean_score", "score", "relevance", "trend_boost", "shelf_life", "hours_to_post",
                   "edited", "model_version", "rating_interest", "rating_factuality", "rated_at", "updated_at")
        names = ("sp", "cp", "kind", "topic", "outlet", "band", "rel", "lean", "lean_s", "score", "relev", "trend", "shelf",
                 "hours", "edited", "model", "interest", "fact", "rated", "now")
        update = ", ".join(f"{c} = :{n}" for c, n in zip(columns[1:], names[1:], strict=True))
        await conn.execute(text(
            f"INSERT INTO curator_post ({', '.join(columns)}) VALUES ({', '.join(':' + n for n in names)}) "
            f"ON CONFLICT (scheduled_post_id) DO UPDATE SET {update}"), values)
        await conn.execute(text("DELETE FROM curator_rating_reason WHERE scheduled_post_id = :sp"), {"sp": values["sp"]})
        for reason in dict.fromkeys(r.strip()[:100] for r in rating.get("reasons") or [] if isinstance(r, str) and r.strip()):
            await conn.execute(text("INSERT INTO curator_rating_reason (scheduled_post_id, reason) VALUES (:sp, :r)"),
                               {"sp": values["sp"], "r": reason})
