"""Starting topics and sources, from the spec. Idempotent: matched by name.

An existing row is never changed where the operator may have edited it. The
one exception is a field that is still empty -- a column added after the row
was seeded (attribution, a topic's hashtags and Threads topic) -- which is
filled in, so re-running ``seed`` after an upgrade brings old rows up to date.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.config import CuratorSettings
from hub.curator.models import Source, Topic
from hub.curator.sources import deleted_names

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
        "description": "Look for: peer-reviewed research and discoveries, space missions, AI and major tech-industry news, cybersecurity incidents, product launches that change how people live. Skip: health and medical news (that is Health), gadget deals and reviews, rumours about unannounced products, press releases dressed as studies.",
        "keywords": ["science", "scientists", "research", "study", "nasa", "space",
                     "artificial intelligence", "ai", "technology", "tech"],
        "weight": 1.0,
        "hashtags": ["Science", "Technology"],
        "threads_topic": "Science",
    },
    {
        "name": "Health",
        "category": "Health",
        "description": "Look for: outbreaks and public-health guidance (CDC, WHO), FDA "
                       "approvals, recalls and drug pricing, health-care policy and "
                       "insurance (Medicare, Medicaid, the ACA), hospital and health-system "
                       "news, medical studies with real public impact. Skip: wellness and "
                       "diet tips, supplement or fitness promotion, celebrity health "
                       "gossip, press releases dressed as studies.",
        "keywords": ["health", "healthcare", "hospital", "medicare", "medicaid", "fda",
                     "cdc", "vaccine", "outbreak", "drug", "patients", "health insurance",
                     "nih", "disease", "public health"],
        "weight": 1.0,
        "hashtags": ["Health", "Healthcare"],
        "threads_topic": "Health",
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
    'Science and Technology': ['Scientific research, space, medicine and the technology industry.',
                               'Look for: peer-reviewed research and discoveries, space missions, medical breakthroughs, AI and major tech-industry news, cybersecurity incidents, product launches that change how people live. Skip: gadget deals and reviews, rumours about unannounced products, press releases dressed as studies.'],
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
    # Magazines the operator subscribes to. The curator reads only the free feed
    # (headline and summary); a post links to the article, paywall and all.
    {"name": "The New Yorker Latest", "url": "https://www.newyorker.com/feed/latest/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker Reporting", "url": "https://www.newyorker.com/feed/magazine/reporting/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker Magazine", "url": "https://www.newyorker.com/feed/magazine/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker News", "url": "https://www.newyorker.com/feed/news/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker The Lede", "url": "https://www.newyorker.com/feed/the-lede/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker The Financial Page", "url": "https://www.newyorker.com/feed/magazine/the-financial-page/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker Culture", "url": "https://www.newyorker.com/feed/culture/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The New Yorker Science & Technology", "url": "https://www.newyorker.com/feed/science/science-and-technology/rss",
     "credibility": 0.9, "attribution": "The New Yorker"},
    {"name": "The Atlantic", "url": "https://www.theatlantic.com/feed/all/",
     "credibility": 0.85, "attribution": "The Atlantic"},
    {"name": "Foreign Affairs", "url": "https://www.foreignaffairs.com/rss.xml",
     "credibility": 0.9, "attribution": "Foreign Affairs"},
    # Major outlets, then government agencies -- first-hand, so high credibility
    # on facts, though a press release is the agency's own account -- then others.
    {"name": "NYT World", "url": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT US", "url": "https://rss.nytimes.com/services/xml/rss/nyt/US.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Politics", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Business", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Economy", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Technology", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Science", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Science.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Climate", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Climate.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "NYT Arts", "url": "https://rss.nytimes.com/services/xml/rss/nyt/Arts.xml",
     "credibility": 0.9, "attribution": "The New York Times"},
    {"name": "The Guardian World", "url": "https://www.theguardian.com/world/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian US", "url": "https://www.theguardian.com/us-news/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Business", "url": "https://www.theguardian.com/business/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Technology", "url": "https://www.theguardian.com/technology/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Science", "url": "https://www.theguardian.com/science/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Climate", "url": "https://www.theguardian.com/environment/climate-crisis/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Culture", "url": "https://www.theguardian.com/culture/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "The Guardian Games", "url": "https://www.theguardian.com/games/rss",
     "credibility": 0.85, "attribution": "The Guardian"},
    {"name": "Bureau of Labor Statistics", "url": "https://www.bls.gov/feed/bls_latest.rss",
     "credibility": 0.9, "attribution": "the Bureau of Labor Statistics"},
    {"name": "Bureau of Economic Analysis", "url": "https://apps.bea.gov/rss/rss.xml",
     "credibility": 0.9, "attribution": "the Bureau of Economic Analysis"},
    {"name": "SEC press releases", "url": "https://www.sec.gov/news/pressreleases.rss",
     "credibility": 0.9, "attribution": "the SEC"},
    {"name": "FTC press releases", "url": "https://www.ftc.gov/feeds/press-release.xml",
     "credibility": 0.9, "attribution": "the FTC"},
    {"name": "CFPB newsroom", "url": "https://www.consumerfinance.gov/about-us/newsroom/feed/",
     "credibility": 0.9, "attribution": "the Consumer Financial Protection Bureau"},
    {"name": "State Department press releases", "url": "https://www.state.gov/rss-feed/press-releases/feed/",
     "credibility": 0.9, "attribution": "the State Department"},
    {"name": "FDA press releases", "url": "https://www.fda.gov/about-fda/contact-fda/stay-informed/rss-feeds/press-releases/rss.xml",
     "credibility": 0.9, "attribution": "the FDA"},
    {"name": "NIH news releases", "url": "https://www.nih.gov/news-releases/feed.xml",
     "credibility": 0.9, "attribution": "the NIH"},
    {"name": "NASA news releases", "url": "https://www.nasa.gov/news-release/feed/",
     "credibility": 0.9, "attribution": "NASA"},
    {"name": "ProPublica", "url": "https://www.propublica.org/feeds/propublica/main",
     "credibility": 0.9, "attribution": "ProPublica"},
    {"name": "The Conversation US", "url": "https://theconversation.com/us/articles.atom",
     "credibility": 0.85, "attribution": "The Conversation"},
    {"name": "PBS NewsHour", "url": "https://www.pbs.org/newshour/feeds/rss/headlines",
     "credibility": 0.85, "attribution": "PBS NewsHour"},
    {"name": "The Economist", "url": "https://www.economist.com/latest/rss.xml",
     "credibility": 0.9, "attribution": "The Economist"},
    {"name": "Politico", "url": "https://rss.politico.com/politics-news.xml",
     "credibility": 0.8, "attribution": "Politico"},
    {"name": "Axios", "url": "https://api.axios.com/feed/",
     "credibility": 0.8, "attribution": "Axios"},
    {"name": "CNBC Top News", "url": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
     "credibility": 0.8, "attribution": "CNBC"},
    {"name": "Ars Technica", "url": "https://feeds.arstechnica.com/arstechnica/index",
     "credibility": 0.85, "attribution": "Ars Technica"},
    {"name": "The Verge", "url": "https://www.theverge.com/rss/index.xml",
     "credibility": 0.8, "attribution": "The Verge"},
    {"name": "Al Jazeera", "url": "https://www.aljazeera.com/xml/rss/all.xml",
     "credibility": 0.75, "attribution": "Al Jazeera"},
    {"name": "Variety", "url": "https://variety.com/feed/",
     "credibility": 0.8, "attribution": "Variety"},
    {"name": "The Hollywood Reporter", "url": "https://www.hollywoodreporter.com/feed/",
     "credibility": 0.8, "attribution": "The Hollywood Reporter"},
]

TEXAS_RSS_SOURCES: list[dict] = [
    # Texas outlets, named "Texas: ..." so they read as Texas on the Sources page.
    {"name": "Texas: Texas Standard", "url": "https://www.texasstandard.org/feed/",
     "credibility": 0.85, "attribution": "Texas Standard"},
    {"name": "Texas: Texas Monthly", "url": "https://www.texasmonthly.com/feed/",
     "credibility": 0.85, "attribution": "Texas Monthly"},
    {"name": "Texas: Texas Observer", "url": "https://www.texasobserver.org/feed/",
     "credibility": 0.8, "attribution": "The Texas Observer"},
    {"name": "Texas: Houston Public Media", "url": "https://www.houstonpublicmedia.org/feed/",
     "credibility": 0.85, "attribution": "Houston Public Media"},
    {"name": "Texas: Dallas Morning News",
     "url": "https://www.dallasnews.com/arc/outboundfeeds/rss/?outputType=xml",
     "credibility": 0.85, "attribution": "The Dallas Morning News"},
    {"name": "Texas: San Antonio Report", "url": "https://sanantonioreport.org/feed/",
     "credibility": 0.8, "attribution": "San Antonio Report"},
]

#: A topic's search, written as for Google (words, "phrases", OR, -word).
#: Google News first, GDELT if it fails, NewsAPI only with a key
#: (``collection._search``). Articles are credited to the outlet that
#: published them, so a search's own credibility is never shown to the model.
SEARCH_SOURCES: list[dict] = [
    {"name": "Search: Federal Reserve", "query": '"Federal Reserve" OR FOMC OR "interest rates"'},
    {"name": "Search: Geopolitics", "query": "diplomacy OR NATO OR sanctions"},
    {"name": "Search: Texas", "query": "Texas (legislature OR governor OR Austin)"},
    {"name": "Search: National Politics", "query": 'Congress OR "White House" OR "Supreme Court"'},
    {"name": "Search: State Politics", "query": '(governor OR "state legislature") -Texas'},
    {"name": "Search: Science and Technology", "query": 'science OR NASA OR "artificial intelligence"'},
    {"name": "Search: Business", "query": "earnings OR merger OR layoffs OR IPO"},
    {"name": "Search: Environment", "query": "climate OR wildfire OR emissions OR drought"},
    {"name": "Search: Weird News", "query": 'bizarre OR "odd news" OR "florida man"'},
    {"name": "Search: Gaming", "query": '"video game" OR esports OR speedrun OR "gaming world record"'},
    {"name": "Search: Entertainment", "query": '"box office" OR Hollywood OR celebrity OR album'},
    # Texas state agencies, as news of them: few publish a feed of their own,
    # and those that do could not be checked from where this was written.
    {"name": "Texas: Governor's Office", "query": '"Texas governor" OR "Governor of Texas"'},
    {"name": "Texas: Attorney General", "query": '"Texas attorney general"'},
    {"name": "Texas: Comptroller", "query": '"Texas comptroller"'},
    {"name": "Texas: Legislature", "query": '"Texas Legislature" OR "Texas House" OR "Texas Senate"'},
    {"name": "Texas: Education Agency", "query": '"Texas Education Agency"'},
    {"name": "Texas: ERCOT and the grid", "query": 'ERCOT OR "Texas power grid"'},
    {"name": "Texas: Railroad Commission", "query": '"Texas Railroad Commission"'},
    {"name": "Texas: Department of Transportation", "query": 'TxDOT OR "Texas Department of Transportation"'},
    {"name": "Texas: Health and Human Services", "query": '"Texas Health and Human Services" OR "Texas Department of State Health Services"'},
    {"name": "Texas: Workforce Commission", "query": '"Texas Workforce Commission"'},
    {"name": "Texas: Parks and Wildlife", "query": '"Texas Parks and Wildlife"'},
    {"name": "Texas: Department of Public Safety", "query": '"Texas Department of Public Safety" OR "Texas DPS"'},
    {"name": "Texas: Environmental Quality", "query": '"Texas Commission on Environmental Quality" OR TCEQ'},
    {"name": "Texas: Courts", "query": '"Texas Supreme Court" OR "Texas Court of Criminal Appeals"'},
]

#: The NewsAPI searches an earlier seed added, one per topic. Searches now go
#: to Google News first, with NewsAPI as the last backup, so these are turned
#: off -- not deleted, since articles they found are credited through them.
RETIRED_NEWSAPI_SOURCES = (
    "NewsAPI: Federal Reserve", "NewsAPI: Geopolitics", "NewsAPI: Texas",
    "NewsAPI: National Politics", "NewsAPI: State Politics",
    "NewsAPI: Science and Technology", "NewsAPI: Business", "NewsAPI: Environment",
    "NewsAPI: Weird News", "NewsAPI: Gaming", "NewsAPI: Entertainment",
)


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
    # A source the operator deleted stays deleted.
    existing_sources = set(sources) | await deleted_names(session)
    for spec in [*RSS_SOURCES, *TEXAS_RSS_SOURCES]:
        source = sources.get(spec["name"])
        if source is None and spec["name"] in existing_sources:
            continue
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
    for spec in SEARCH_SOURCES:
        if spec["name"] not in existing_sources:
            session.add(
                Source(
                    name=spec["name"],
                    source_type="search",
                    config={"query": spec["query"]},
                    credibility=0.5,
                    is_active=True,
                )
            )
            added["sources"] += 1
    for name in RETIRED_NEWSAPI_SOURCES:
        source = sources.get(name)
        if source is not None and source.source_type == "newsapi" and source.is_active:
            source.is_active = False
            added["retired"] = added.get("retired", 0) + 1

    await session.commit()
    return added
