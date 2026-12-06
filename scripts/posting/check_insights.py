"""Ask Facebook, Instagram and Threads for one post's numbers, and print what
Meta actually answers.

The Results page shows a one-line summary of why numbers are missing; this
shows the raw reply behind it. Read-only: it posts nothing and stores nothing.
Tokens are never printed.

    sudo -u www-data venv/bin/python scripts/check_insights.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import select

from hub.posting.database import SessionLocal, dispose_engine
from hub.posting.models import PublishedPost
from hub.posting.services.platforms import facebook, instagram, registry, threads
from hub.posting.services.platforms.meta_graph import GRAPH_VERSION

PLATFORMS = ("facebook", "instagram", "threads")


def _show(label: str, response) -> None:
    try:
        body = response.json()
    except ValueError:
        body = response.text[:500]
    print(f"  {label}: HTTP {response.status_code}")
    print("   ", json.dumps(body, indent=2)[:1500].replace("\n", "\n    "))


async def _latest(session, platform: str) -> str | None:
    return await session.scalar(
        select(PublishedPost.external_id)
        .where(PublishedPost.platform == platform, PublishedPost.external_id.is_not(None),
               PublishedPost.status == "live", ~PublishedPost.external_id.startswith("dryrun-"))
        .order_by(PublishedPost.posted_at.desc())
        .limit(1)
    )


async def check(platform: str, session) -> None:
    print(f"\n=== {platform} ===")
    creds = await registry.load_credentials(session, platform)
    if not creds:
        print("  No credentials stored.")
        return
    post_id = await _latest(session, platform)
    print(f"  Latest live post: {post_id or 'none found'}")

    if platform == "facebook":
        adapter = facebook.FacebookAdapter(creds)
        auth = adapter._auth()
        async with facebook.build_client() as client:
            # What kind of token is stored, and what it may do. A user token
            # here instead of the Page's own is the usual mistake.
            _show("token", await client.get("/debug_token", params={**auth, "input_token": auth["access_token"]}))
            if post_id:
                _show("insights", await client.get(f"/{post_id}/insights", params={
                    **auth, "metric": "post_media_view,post_total_media_view_unique"}))
    elif platform == "instagram":
        adapter = instagram.InstagramAdapter(creds)
        auth = adapter._auth()
        print(f"  Token kind: {'Instagram login' if instagram.is_instagram_login_token(adapter._token()) else 'Facebook login'}")
        async with adapter._client() as client:
            if post_id:
                _show("insights", await client.get(f"/{post_id}/insights", params={
                    **auth, "metric": "reach,saved,views,shares"}))
    else:
        adapter = threads.ThreadsAdapter(creds)
        auth = {"access_token": adapter._token()}
        async with threads.build_client() as client:
            if post_id:
                _show("insights", await client.get(f"/v1.0/{post_id}/insights", params={
                    **auth, "metric": "views,likes,replies,reposts,quotes,shares"}))

    if post_id:
        try:
            metrics = await adapter.fetch_metrics(post_id)
            print(f"  What the app makes of it: likes={metrics.likes} replies={metrics.replies} "
                  f"reposts={metrics.reposts} views={metrics.views} missing={metrics.missing!r}")
        except Exception as exc:  # the point is to see whatever it is
            print(f"  What the app makes of it: {type(exc).__name__}: {exc}")


async def main() -> None:
    print(f"Graph API {GRAPH_VERSION}")
    try:
        async with SessionLocal() as session:
            for platform in PLATFORMS:
                try:
                    await check(platform, session)
                except Exception as exc:
                    print(f"  Could not check: {type(exc).__name__}: {exc}")
    finally:
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
