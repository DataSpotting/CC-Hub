"""Finding the ratings that belong to a source, at lookup time.

Nothing is stored: a source's matches are derived from its feed address, the
addresses of its articles and its name each time they are wanted, so there is
no table of "which feed is which outlet" to go stale. A domain match beats a
name match -- a domain is the outlet's own, a name is only how two lists spell
it -- and a name must agree exactly after ``normalise.name_key``. A publisher
whose name is itself an address ("AFP.com") is matched as that domain. A source
that matches nothing is listed, never given the nearest outlet's rating.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.curator.models import Article, OutletRating, Source, SourceBridge
from hub.curator.ratings.aliases import load_aliases
from hub.curator.ratings.normalise import domain_of, domain_suffixes, name_key

#: Google News links name Google, not the outlet; the outlet's own address
#: only replaces them when a post is drafted.
AGGREGATOR_DOMAINS = frozenset({"news.google.com", "google.com", "news.yahoo.com"})

#: Source kinds that stand for one outlet. A "search" source collects many.
OUTLET_SOURCE_TYPES = ("rss", "publisher")

ARTICLES_TO_LOOK_AT = 20


@dataclass(frozen=True)
class Match:
    rating: OutletRating
    #: "bridge", "alias", "domain" or "name".
    how: str


@dataclass
class MatchReport:
    matched: list[tuple[Source, list[Match]]] = field(default_factory=list)
    #: Most articles first: the outlets whose missing rating costs the most.
    unmatched: list[Source] = field(default_factory=list)
    #: Stored articles per source id (every article not yet pruned).
    articles: dict[int, int] = field(default_factory=dict)

    @property
    def total_articles(self) -> int:
        return sum(self.articles.values())

    @property
    def rated_articles(self) -> int:
        return sum(self.articles.get(source.id, 0) for source, _ in self.matched)


def _candidates(host: str | None) -> list[str]:
    return [d for d in domain_suffixes(host) if d not in AGGREGATOR_DOMAINS]


async def domain_groups(session: AsyncSession, source: Source) -> list[list[str]]:
    """Candidate domains in the order they are trusted: the feed's own host, then
    the hosts of the source's recent articles.

    Kept as separate groups so a roundup feed linking to other sites cannot
    outvote its own address: the first group that matches anything decides.
    """
    groups: list[list[str]] = []
    feed = (source.config or {}).get("url") if isinstance(source.config, dict) else None
    if isinstance(feed, str):
        groups.append(_candidates(domain_of(feed)))
    article_hosts: list[str] = []
    urls = await session.scalars(
        select(Article.url)
        .where(Article.source_id == source.id)
        .order_by(Article.id.desc())
        .limit(ARTICLES_TO_LOOK_AT)
    )
    for url in urls:
        for candidate in _candidates(domain_of(urlsplit(url).netloc)):
            if candidate not in article_hosts:
                article_hosts.append(candidate)
    groups.append(article_hosts)
    # "AFP.com" or "foxnews.com" as an outlet name: no spaces, and a domain.
    if not re.search(r"\s", source.name or ""):
        groups.append(_candidates(domain_of(source.name)))
    return [group for group in groups if group]


async def ratings_for_source(
    session: AsyncSession, source: Source, aliases: dict[str, str] | None = None
) -> list[Match]:
    """The ratings for a source: a bridge, an alias, a domain, then an exact name."""
    aliases = load_aliases() if aliases is None else aliases
    keys = {key for key in (name_key(source.name), name_key(source.credit)) if key}
    # A bridge the operator made is a decision and beats every rule below.
    bridges = (
        await session.scalars(select(SourceBridge).where(SourceBridge.name_key.in_(keys)))
        if keys else []
    )
    for bridge in bridges:
        rating = await session.scalar(
            select(OutletRating).where(
                OutletRating.provider == bridge.provider,
                OutletRating.provider_id == bridge.provider_id,
            )
        )
        if rating is not None:
            return [Match(rating, "bridge")]
    for name in (source.name, source.credit):
        address = aliases.get(name_key(name))
        if address:
            found = (
                await session.scalars(
                    select(OutletRating)
                    .where(OutletRating.domain == address)
                    .order_by(OutletRating.provider, OutletRating.id)
                )
            ).all()
            if found:
                return [Match(rating, "alias") for rating in found]
    for domains in await domain_groups(session, source):
        found = (
            await session.scalars(
                select(OutletRating)
                .where(OutletRating.domain.in_(domains))
                .order_by(OutletRating.provider, OutletRating.id)
            )
        ).all()
        if found:
            return [Match(rating, "domain") for rating in found]
    if not keys:
        return []
    found = (
        await session.scalars(
            select(OutletRating)
            .where(OutletRating.name_key.in_(keys))
            .order_by(OutletRating.provider, OutletRating.id)
        )
    ).all()
    return [Match(rating, "name") for rating in found]


async def match_report(
    session: AsyncSession, aliases: dict[str, str] | None = None
) -> MatchReport:
    """Every active outlet-like source, split into matched and not.

    Unmatched sources come back busiest first: a thousand one-off publisher
    names are noise, and the few that supply most stories are what matter.
    """
    aliases = load_aliases() if aliases is None else aliases
    report = MatchReport()
    report.articles = dict(
        (await session.execute(
            select(Article.source_id, func.count()).group_by(Article.source_id)
        )).all()
    )
    sources = await session.scalars(
        select(Source)
        .where(Source.source_type.in_(OUTLET_SOURCE_TYPES), Source.is_active.is_(True))
        .order_by(Source.name)
    )
    for source in sources:
        matches = await ratings_for_source(session, source, aliases)
        if matches:
            report.matched.append((source, matches))
        else:
            report.unmatched.append(source)
    report.unmatched.sort(key=lambda s: (-report.articles.get(s.id, 0), s.name))
    return report
