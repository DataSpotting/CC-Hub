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
        "description": "Look for: rate decisions and FOMC statements, Fed officials' "
                       "speeches and testimony, inflation and jobs data as they bear on "
                       "the Fed, the Fed's balance sheet and bank supervision. Skip: "
                       "generic stock-market moves, personal-finance advice, and opinion "
                       "pieces predicting rates.",
        "keywords": ["federal reserve", "fed", "interest rates", "jerome powell", "fomc",
                     "monetary policy", "inflation"],
        "weight": 2.0,
        "hashtags": ["Economy", "FederalReserve"],
        "threads_topic": "Economy",
    },
    {
        "name": "Geopolitics",
        "category": "Foreign Affairs",
        "description": "Look for: diplomacy and summits, wars and ceasefires, sanctions "
                       "and trade measures between countries, alliances (NATO, the UN), "
                       "elections abroad with global stakes. Skip: domestic crime abroad, "
                       "travel and lifestyle stories, celebrity news from other countries.",
        "keywords": ["china", "russia", "nato", "ukraine", "diplomacy", "sanctions"],
        "weight": 1.5,
        "hashtags": ["WorldNews", "Geopolitics"],
        "threads_topic": "World News",
    },
    {
        "name": "Texas News",
        "category": "Local",
        "description": "Look for: the Texas Legislature, the governor and state agencies, "
                       "Texas courts, major Texas cities' government, the grid (ERCOT), "
                       "the border, and big Texas economic or weather events. Skip: local "
                       "sports scores, single-incident crime with no wider impact, "
                       "restaurant and event listings.",
        "keywords": ["texas", "austin", "dallas", "houston", "san antonio", "legislature"],
        "weight": 1.0,
        "hashtags": ["Texas", "TexasNews"],
        "threads_topic": "Texas",
    },
    {
        "name": "National Politics",
        "category": "Politics",
        "description": "Look for: Congress and the bills it passes or blocks, the White "
                       "House and executive orders, Supreme Court rulings, federal "
                       "agencies and appointments, federal elections. Skip: campaign "
                       "horse-race chatter and polls with no news, pundit opinion, "
                       "politicians' personal gossip.",
        "keywords": ["congress", "senate", "house of representatives", "white house",
                     "president", "supreme court", "federal agency", "capitol hill"],
        "weight": 1.0,
        "hashtags": ["Politics", "USPolitics"],
        "threads_topic": "Politics",
    },
    {
        "name": "State Politics",
        "category": "Politics",
        "description": "Look for: governors, state legislatures and ballot measures in US "
                       "states other than Texas, state court rulings, and state laws that "
                       "set national trends. Skip: Texas (that is Texas News), "
                       "city-council business, single-district races.",
        "keywords": ["governor", "state legislature", "state senate", "state house",
                     "attorney general", "ballot measure", "statehouse"],
        "weight": 1.0,
        "hashtags": ["StatePolitics", "Politics"],
        "threads_topic": "Politics",
    },
    {
        "name": "Science and Technology",
        "category": "Science & Tech",
        "description": "Look for: peer-reviewed research and discoveries, space missions, "
                       "medical breakthroughs, AI and major tech-industry news, "
                       "cybersecurity incidents, product launches that change how people "
                       "live. Skip: gadget deals and reviews, rumours about unannounced "
                       "products, press releases dressed as studies.",
        "keywords": ["science", "scientists", "research", "study", "nasa", "space",
                     "artificial intelligence", "ai", "technology", "tech"],
        "weight": 1.0,
        "hashtags": ["Science", "Technology"],
        "threads_topic": "Science",
    },
    {
        "name": "Business",
        "category": "Business",
        "description": "Look for: earnings from large companies, mergers and acquisitions, "
                       "layoffs and hiring, markets moving on real news, strikes and "
                       "labour disputes, trade and tariffs. Skip: stock tips, sponsored "
                       "content, routine executive appointments.",
        "keywords": ["business", "earnings", "stocks", "stock market", "company", "ceo",
                     "merger", "acquisition", "layoffs", "wall street"],
        "weight": 1.0,
        "hashtags": ["Business", "Markets"],
        "threads_topic": "Business",
    },
    {
        "name": "Environment",
        "category": "Environment",
        "description": "Look for: climate research and policy, extreme weather and "
                       "disasters, wildfires, pollution and EPA actions, conservation and "
                       "endangered species, energy transition. Skip: everyday weather "
                       "forecasts, eco-product promotions.",
        "keywords": ["climate", "environment", "emissions", "wildfire", "hurricane",
                     "pollution", "epa", "drought", "conservation", "flooding"],
        "weight": 1.0,
        "hashtags": ["Environment", "Climate"],
        "threads_topic": "Environment",
    },
    {
        "name": "Weird News",
        "category": "Offbeat",
        "description": "Look for: true stories that are odd, funny or surprising -- "
                       "strange animal behaviour, unusual records, bizarre lawsuits, "
                       "quirky local events. Skip: tragedies played for laughs, unverified "
                       "viral claims, cruelty.",
        "keywords": ["bizarre", "odd", "strange", "unusual", "weird", "quirky",
                     "florida man"],
        "weight": 1.0,
        "hashtags": ["WeirdNews", "OddNews"],
        "threads_topic": "Weird News",
    },
    {
        "name": "Entertainment",
        "category": "Entertainment",
        "description": "Look for: major film, TV and music releases, box-office results, "
                       "awards, industry deals and strikes, notable deaths and milestones "
                       "in entertainment. Skip: celebrity relationship gossip, paparazzi "
                       "stories, listicles.",
        "keywords": ["movie", "film", "music", "album", "tv", "television", "celebrity",
                     "box office", "streaming", "hollywood"],
        "weight": 1.0,
        "hashtags": ["Entertainment"],
        "threads_topic": "Entertainment",
    },
    {
        "name": "Gaming",
        "category": "Gaming",
        "description": "Look for: game releases and big announcements, studios and "
                       "publishers, consoles and platforms, the games industry's "
                       "business (deals, layoffs, sales), esports, and gaming-adjacent "
                       "feats: world records, speedruns, Games Done Quick and other "
                       "charity marathons. Skip: reviews of minor titles, deals and "
                       "sales roundups, patch notes, rumours about unannounced games.",
        "keywords": ["video game", "video games", "gaming", "game studio", "nintendo",
                     "playstation", "xbox", "steam", "esports", "speedrun", "speedrunner",
                     "world record", "guinness", "games done quick"],
        "weight": 1.0,
        "hashtags": ["Gaming", "VideoGames"],
        "threads_topic": "Gaming",
    },
]

#: Descriptions an earlier ``seed`` wrote. A topic whose description is still
#: one of these was never edited, so ``seed`` brings it up to the current one;
#: any other text is the operator's and is left alone.
PREVIOUS_DESCRIPTIONS: dict[str, list[str]] = {
    'Federal Reserve Policy': ["Interest rates, monetary policy, the Fed's decisions and outlook."],
    'Geopolitics': ['International relations, diplomacy, conflicts and alliances.'],
    'Texas News': ['State politics and regional news in Texas.'],
    'National Politics': ['The US federal government: Congress, the White House, the Supreme Court and federal agencies.'],
    'State Politics': ['State governments and politics in US states other than Texas (Texas stories belong to Texas News).'],
    'Science and Technology': ['Scientific research, space, medicine and the technology industry.'],
    'Business': ['Companies, markets, earnings, deals and jobs.'],
    'Environment': ['Climate, weather extremes, conservation and pollution.'],
    'Weird News': ['Odd, surprising or funny true stories.'],
    'Entertainment': ['Film, TV, music, celebrities and the entertainment business.'],
}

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
    {"name": "IGN", "url": "https://feeds.feedburner.com/ign/all", "credibility": 0.75,
     "attribution": "IGN"},
    {"name": "Polygon", "url": "https://www.polygon.com/rss/index.xml", "credibility": 0.8,
     "attribution": "Polygon"},
    {"name": "PC Gamer", "url": "https://www.pcgamer.com/rss/", "credibility": 0.75,
     "attribution": "PC Gamer"},
    {"name": "GamesIndustry.biz", "url": "https://www.gamesindustry.biz/feed",
     "credibility": 0.85, "attribution": "GamesIndustry.biz"},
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
    {"name": "NewsAPI: Gaming",
     "query": '"video game" OR esports OR speedrun OR "gaming world record"'},
    {"name": "NewsAPI: Entertainment",
     "query": '"box office" OR Hollywood OR celebrity OR album'},
]


async def seed(session: AsyncSession, settings: CuratorSettings) -> dict[str, int]:
    added = {"topics": 0, "sources": 0, "descriptions": 0}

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
        if topic.description != spec["description"] and (
            topic.description is None
            or topic.description in PREVIOUS_DESCRIPTIONS.get(spec["name"], [])
        ):
            topic.description = spec["description"]
            added["descriptions"] += 1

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
