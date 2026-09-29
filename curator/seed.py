"""Starting topics and sources, from the spec. Idempotent: matched by name,
and an existing row is never changed -- the operator may have edited it."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from curator.config import CuratorSettings
from curator.models import Source, Topic

TOPICS: list[dict] = [
    {
        "name": "Federal Reserve Policy",
        "category": "Economy",
        "description": "Interest rates, monetary policy, the Fed's decisions and outlook.",
        "keywords": ["federal reserve", "fed", "interest rates", "jerome powell", "fomc",
                     "monetary policy", "inflation"],
        "weight": 2.0,
    },
    {
        "name": "Geopolitics",
        "category": "Foreign Affairs",
        "description": "International relations, diplomacy, conflicts and alliances.",
        "keywords": ["china", "russia", "nato", "ukraine", "diplomacy", "sanctions"],
        "weight": 1.5,
    },
    {
        "name": "Texas News",
        "category": "Local",
        "description": "State politics and regional news in Texas.",
        "keywords": ["texas", "austin", "dallas", "houston", "san antonio", "legislature"],
        "weight": 1.0,
    },
]

#: Feed URLs as each publisher documents them. They could not be fetched from
#: the environment this was written in, so a wrong one shows up as an error
#: on the Sources page after the first run -- fix or disable it there.
RSS_SOURCES: list[dict] = [
    {"name": "Federal Reserve press releases",
     "url": "https://www.federalreserve.gov/feeds/press_all.xml", "credibility": 0.95},
    {"name": "NPR World", "url": "https://feeds.npr.org/1004/rss.xml", "credibility": 0.85},
    {"name": "NPR Economy", "url": "https://feeds.npr.org/1017/rss.xml", "credibility": 0.85},
    {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
     "credibility": 0.85},
    {"name": "Texas Tribune", "url": "https://feeds.texastribune.org/feeds/main/",
     "credibility": 0.85},
]

NEWSAPI_SOURCES: list[dict] = [
    {"name": "NewsAPI: Federal Reserve",
     "query": '"Federal Reserve" OR FOMC OR "interest rates"'},
    {"name": "NewsAPI: Geopolitics", "query": "diplomacy OR NATO OR sanctions"},
    {"name": "NewsAPI: Texas", "query": "Texas AND (legislature OR governor OR Austin)"},
]


async def seed(session: AsyncSession, settings: CuratorSettings) -> dict[str, int]:
    added = {"topics": 0, "sources": 0}

    existing_topics = set((await session.scalars(select(Topic.name))).all())
    for spec in TOPICS:
        if spec["name"] not in existing_topics:
            session.add(Topic(is_active=True, **spec))
            added["topics"] += 1

    existing_sources = set((await session.scalars(select(Source.name))).all())
    for spec in RSS_SOURCES:
        if spec["name"] not in existing_sources:
            session.add(
                Source(
                    name=spec["name"],
                    source_type="rss",
                    config={"url": spec["url"]},
                    credibility=spec["credibility"],
                    is_active=True,
                )
            )
            added["sources"] += 1
    for spec in NEWSAPI_SOURCES:
        if spec["name"] not in existing_sources:
            session.add(
                Source(
                    name=spec["name"],
                    source_type="newsapi",
                    config={"query": spec["query"]},
                    # Credibility belongs to the publishers a query finds, not
                    # the query, so this value is never shown to the model.
                    credibility=0.5,
                    # Off until there is a key, rather than an error every hour.
                    is_active=bool(settings.newsapi_key),
                )
            )
            added["sources"] += 1

    await session.commit()
    return added
