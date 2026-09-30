"""Starting topics and sources, from the spec. Idempotent: matched by name.

An existing row is never changed where the operator may have edited it. The
one exception is a field that is still empty -- a column added after the row
was seeded (attribution, a topic's hashtags and Threads topic) -- which is
filled in, so re-running ``seed`` after an upgrade brings old rows up to date.
"""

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
        "hashtags": ["Economy", "FederalReserve"],
        "threads_topic": "Economy",
    },
    {
        "name": "Geopolitics",
        "category": "Foreign Affairs",
        "description": "International relations, diplomacy, conflicts and alliances.",
        "keywords": ["china", "russia", "nato", "ukraine", "diplomacy", "sanctions"],
        "weight": 1.5,
        "hashtags": ["WorldNews", "Geopolitics"],
        "threads_topic": "World News",
    },
    {
        "name": "Texas News",
        "category": "Local",
        "description": "State politics and regional news in Texas.",
        "keywords": ["texas", "austin", "dallas", "houston", "san antonio", "legislature"],
        "weight": 1.0,
        "hashtags": ["Texas", "TexasNews"],
        "threads_topic": "Texas",
    },
]

#: Feed URLs as each publisher documents them. They could not be fetched from
#: the environment this was written in, so a wrong one shows up as an error
#: on the Sources page after the first run -- fix or disable it there.
RSS_SOURCES: list[dict] = [
    {"name": "Federal Reserve press releases",
     "url": "https://www.federalreserve.gov/feeds/press_all.xml", "credibility": 0.95,
     "attribution": "the Federal Reserve"},
    {"name": "NPR World", "url": "https://feeds.npr.org/1004/rss.xml", "credibility": 0.85,
     "attribution": "NPR"},
    {"name": "NPR Economy", "url": "https://feeds.npr.org/1017/rss.xml", "credibility": 0.85,
     "attribution": "NPR"},
    {"name": "BBC World", "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
     "credibility": 0.85, "attribution": "BBC News"},
    {"name": "Texas Tribune", "url": "https://feeds.texastribune.org/feeds/main/",
     "credibility": 0.85, "attribution": "The Texas Tribune"},
]

NEWSAPI_SOURCES: list[dict] = [
    {"name": "NewsAPI: Federal Reserve",
     "query": '"Federal Reserve" OR FOMC OR "interest rates"'},
    {"name": "NewsAPI: Geopolitics", "query": "diplomacy OR NATO OR sanctions"},
    {"name": "NewsAPI: Texas", "query": "Texas AND (legislature OR governor OR Austin)"},
]


async def seed(session: AsyncSession, settings: CuratorSettings) -> dict[str, int]:
    added = {"topics": 0, "sources": 0}

    topics = {t.name: t for t in (await session.scalars(select(Topic))).all()}
    for spec in TOPICS:
        topic = topics.get(spec["name"])
        if topic is None:
            session.add(Topic(is_active=True, **spec))
            added["topics"] += 1
            continue
        # Columns added since this row was seeded; an operator's value stays.
        if topic.hashtags is None:
            topic.hashtags = spec["hashtags"]
        if topic.threads_topic is None:
            topic.threads_topic = spec["threads_topic"]

    sources = {s.name: s for s in (await session.scalars(select(Source))).all()}
    existing_sources = set(sources)
    for spec in RSS_SOURCES:
        source = sources.get(spec["name"])
        if source is None:
            session.add(
                Source(
                    name=spec["name"],
                    source_type="rss",
                    config={"url": spec["url"]},
                    credibility=spec["credibility"],
                    attribution=spec["attribution"],
                    is_active=True,
                )
            )
            added["sources"] += 1
        elif source.attribution is None:
            source.attribution = spec["attribution"]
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
