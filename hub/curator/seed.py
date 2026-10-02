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
    {
        "name": "National Politics",
        "category": "Politics",
        "description": "The US federal government: Congress, the White House, the "
                       "Supreme Court and federal agencies.",
        "keywords": ["congress", "senate", "house of representatives", "white house",
                     "president", "supreme court", "federal agency", "capitol hill"],
        "weight": 1.0,
        "hashtags": ["Politics", "USPolitics"],
        "threads_topic": "Politics",
    },
    {
        "name": "State Politics",
        "category": "Politics",
        "description": "State governments and politics in US states other than Texas "
                       "(Texas stories belong to Texas News).",
        "keywords": ["governor", "state legislature", "state senate", "state house",
                     "attorney general", "ballot measure", "statehouse"],
        "weight": 1.0,
        "hashtags": ["StatePolitics", "Politics"],
        "threads_topic": "Politics",
    },
    {
        "name": "Science and Technology",
        "category": "Science & Tech",
        "description": "Scientific research, space, medicine and the technology industry.",
        "keywords": ["science", "scientists", "research", "study", "nasa", "space",
                     "artificial intelligence", "ai", "technology", "tech"],
        "weight": 1.0,
        "hashtags": ["Science", "Technology"],
        "threads_topic": "Science",
    },
    {
        "name": "Business",
        "category": "Business",
        "description": "Companies, markets, earnings, deals and jobs.",
        "keywords": ["business", "earnings", "stocks", "stock market", "company", "ceo",
                     "merger", "acquisition", "layoffs", "wall street"],
        "weight": 1.0,
        "hashtags": ["Business", "Markets"],
        "threads_topic": "Business",
    },
    {
        "name": "Environment",
        "category": "Environment",
        "description": "Climate, weather extremes, conservation and pollution.",
        "keywords": ["climate", "environment", "emissions", "wildfire", "hurricane",
                     "pollution", "epa", "drought", "conservation", "flooding"],
        "weight": 1.0,
        "hashtags": ["Environment", "Climate"],
        "threads_topic": "Environment",
    },
    {
        "name": "Weird News",
        "category": "Offbeat",
        "description": "Odd, surprising or funny true stories.",
        "keywords": ["bizarre", "odd", "strange", "unusual", "weird", "quirky",
                     "florida man"],
        "weight": 1.0,
        "hashtags": ["WeirdNews", "OddNews"],
        "threads_topic": "Weird News",
    },
    {
        "name": "Entertainment",
        "category": "Entertainment",
        "description": "Film, TV, music, celebrities and the entertainment business.",
        "keywords": ["movie", "film", "music", "album", "tv", "television", "celebrity",
                     "box office", "streaming", "hollywood"],
        "weight": 1.0,
        "hashtags": ["Entertainment"],
        "threads_topic": "Entertainment",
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
    {"name": "NPR Politics", "url": "https://feeds.npr.org/1014/rss.xml",
     "credibility": 0.85, "attribution": "NPR"},
    {"name": "NPR Science", "url": "https://feeds.npr.org/1007/rss.xml",
     "credibility": 0.85, "attribution": "NPR"},
    {"name": "NPR Technology", "url": "https://feeds.npr.org/1019/rss.xml",
     "credibility": 0.85, "attribution": "NPR"},
    {"name": "NPR Business", "url": "https://feeds.npr.org/1006/rss.xml",
     "credibility": 0.85, "attribution": "NPR"},
    {"name": "NPR Climate", "url": "https://feeds.npr.org/1025/rss.xml",
     "credibility": 0.85, "attribution": "NPR"},
    {"name": "BBC Business", "url": "https://feeds.bbci.co.uk/news/business/rss.xml",
     "credibility": 0.85, "attribution": "BBC News"},
    {"name": "BBC Technology", "url": "https://feeds.bbci.co.uk/news/technology/rss.xml",
     "credibility": 0.85, "attribution": "BBC News"},
    {"name": "BBC Science & Environment",
     "url": "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml",
     "credibility": 0.85, "attribution": "BBC News"},
    {"name": "BBC Entertainment & Arts",
     "url": "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml",
     "credibility": 0.85, "attribution": "BBC News"},
    {"name": "Stateline", "url": "https://stateline.org/feed/", "credibility": 0.85,
     "attribution": "Stateline"},
    {"name": "UPI Odd News", "url": "https://rss.upi.com/news/odd_news.rss",
     "credibility": 0.75, "attribution": "UPI"},
]

NEWSAPI_SOURCES: list[dict] = [
    {"name": "NewsAPI: Federal Reserve",
     "query": '"Federal Reserve" OR FOMC OR "interest rates"'},
    {"name": "NewsAPI: Geopolitics", "query": "diplomacy OR NATO OR sanctions"},
    {"name": "NewsAPI: Texas", "query": "Texas AND (legislature OR governor OR Austin)"},
    {"name": "NewsAPI: National Politics",
     "query": 'Congress OR "White House" OR "Supreme Court"'},
    {"name": "NewsAPI: State Politics",
     "query": '(governor OR "state legislature") NOT Texas'},
    {"name": "NewsAPI: Science and Technology",
     "query": 'science OR NASA OR "artificial intelligence"'},
    {"name": "NewsAPI: Business", "query": "earnings OR merger OR layoffs OR IPO"},
    {"name": "NewsAPI: Environment", "query": "climate OR wildfire OR emissions OR drought"},
    {"name": "NewsAPI: Weird News", "query": 'bizarre OR "odd news" OR "florida man"'},
    {"name": "NewsAPI: Entertainment",
     "query": '"box office" OR Hollywood OR celebrity OR album'},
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
