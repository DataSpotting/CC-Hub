"""``python -m hub.curator <command>``.

Run from the repository root, so ``curator`` is importable.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from hub.curator import database
from hub.curator.config import get_settings
from hub.curator.ratings import PROVIDERS

STAGES = {
    "collect": ("collect",),
    "trends": ("trends",),
    "score": ("score",),
    "draft": ("draft",),
    "sync": ("sync",),
    "all": ("collect", "trends", "score", "foryou", "draft", "sync", "prune"),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m hub.curator", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database tables")
    sub.add_parser("seed", help="add the starting topics and sources")
    for name, text in (
        ("collect", "fetch every active source"),
        ("trends", "fetch Google Trends"),
        ("score", "score unscored articles with Ollama"),
        ("draft", "draft posts for high-scoring articles"),
        ("sync", "send approved posts to the droplet and read back results"),
        ("all", "collect, trends, score, rank For you, draft, sync, then prune if a day has passed"),
    ):
        cmd = sub.add_parser(name, help=text)
        cmd.add_argument("--dry-run", action="store_true", help="fetch and report; write nothing")
        cmd.add_argument("--limit", type=int,
                         help="score one batch of this many (default: batches of "
                              "SCORE_BATCH_SIZE until nothing is waiting)")
        if name == "score":
            cmd.add_argument("--status", action="store_true",
                             help="show what is waiting to be scored, and what is not and why")
            cmd.add_argument("--article", type=int, metavar="ID",
                             help="score this one article now, whatever state it is in")
            cmd.add_argument("--compare", action="store_true",
                             help="try the models in --models on articles already scored; writes nothing")
            cmd.add_argument("--models", metavar="A,B",
                             help="comma-separated Ollama models for --compare")
    stories = sub.add_parser("stories", help="fold the same story from several outlets into one")
    stories.add_argument("--days", type=int, default=3, help="how far back to look (default 3)")
    stories.add_argument("--dry-run", action="store_true",
                         help="show the groups it would make; write nothing")
    for_you = sub.add_parser("foryou", help="rank this week's articles for the For you feed")
    for_you.add_argument("--report", action="store_true",
                         help="show how well it finds your newest likes; writes nothing")
    retopic = sub.add_parser(
        "retopic", help="re-file stored articles under the current topics (topic only; reads first)"
    )
    retopic.add_argument("--topic", help="only articles that mention this topic's keywords, or have no topic")
    retopic.add_argument("--days", type=int, default=30, help="how far back to look (default 30; 0 = all)")
    retopic.add_argument("--limit", type=int, help="ask about at most this many articles")
    retopic.add_argument("--apply", action="store_true",
                         help="make the changes (without it, only report what would move)")
    prune = sub.add_parser("prune", help="remove old unrated articles")
    prune.add_argument("--dry-run", action="store_true")
    ratings = sub.add_parser(
        "ratings", help="import outlet ratings from a downloaded file, or match them to sources"
    )
    ratings.add_argument("action", choices=[*PROVIDERS, "match", "find", "link"],
                         help="a provider to import, 'match' to see which sources have ratings, "
                              "'find' to search the stored ratings, or 'link' to re-tie every "
                              "source to its rating (after an import or an alias change)")
    ratings.add_argument("terms", nargs="*", help="for 'find': words in an outlet's name or address")
    ratings.add_argument("--from-file", type=Path,
                         help="the provider's downloaded JSON file; a bare name is also looked "
                              "for in the data folder's 'ratings'")
    ratings.add_argument("--dry-run", action="store_true",
                         help="read the file and report what is in it; write nothing")
    ratings.add_argument("--force", action="store_true",
                         help="import again although the provider was imported recently")
    email = sub.add_parser("email", help="pull newsletter digests from the PC (EMAIL_FEED_URL)")
    email.add_argument("--dry-run", action="store_true", help="read the feed; write nothing")
    email.add_argument("--reset-cursor", action="store_true",
                       help="start over from the PC's first item (after its file was rebuilt)")
    sub.add_parser("serve", help="run the web page, with the schedule inside it")
    sub.add_parser("hash-password",
                   help="make the CURATOR_PASSWORD_HASH and CURATOR_SESSION_SECRET lines for the login")
    return parser


def _print_cycle(report, *, dry_run: bool = False) -> None:
    if report.collection is not None:
        for source in report.collection.sources:
            if source.error:
                print(f"  ✗ {source.name}: {source.error}")
            elif dry_run:
                print(f"  ✓ {source.name}: {source.fetched} fetched")
            else:
                r = source.result
                print(
                    f"  ✓ {source.name}: {source.fetched} fetched, {r.stored} new, "
                    f"{r.duplicates} duplicates"
                )
        if not dry_run:
            totals = report.collection.totals
            print(f"Collected: {totals.stored} new, {totals.duplicates} duplicates.")
    if report.trends is not None:
        count, error = report.trends
        print(f"Trends: {error}" if error else f"Trends: {count} stored.")
    if report.cross is not None:
        c = report.cross
        print(f"Trending widely: {c.clusters} topics on 2+ boards ({c.method})."
              + (f" {c.note}" if c.note else ""))
    if report.scoring is not None:
        s = report.scoring
        if s.folded:
            print(f"Folded {s.folded} copies of stories already stored from another outlet.")
        if s.folded_note:
            print(s.folded_note)
        for title, score in s.results:
            print(f"  {score:5.1f}  {title[:90]}")
        print(f"Scored: {s.scored}, unusable replies: {s.rejected}, errors: {s.errors}"
              f", Ollama unavailable: {s.unavailable}.")
        if s.stopped:
            print(f"Stopped early: {s.stopped}")
        elif s.unavailable_error:
            print(f"Ollama could not be used (the run went on): {s.unavailable_error}")
    if report.for_you is not None:
        _print_for_you(report.for_you)
    if report.drafting is not None:
        d = report.drafting
        for title in d.titles:
            print(f"  drafted: {title[:90]}")
        if d.skipped:
            print(f"Drafts: {d.skipped}")
        else:
            print(f"Drafts: {d.drafted} new ({d.flagged} need a look), {d.failed} failed.")
        if d.stopped:
            print(f"Stopped early: {d.stopped}")
    if report.sync is not None:
        s = report.sync
        if s.sent is not None:
            print(
                f"Sent: {len(s.sent.queued)} handed over, {len(s.sent.refused)} refused, "
                f"{len(s.sent.waiting)} waiting for the droplet."
            )
        print(f"Still posting on the droplet: {s.still_queued}.")
        if s.error:
            print(f"Droplet: {s.error}")
    if report.pruned is not None:
        _print_prune(report.pruned, get_settings())
    for note in report.notes or []:
        print(note)


def _print_prune(result, settings, *, dry_run: bool = False) -> None:
    from hub.curator.housekeeping import (
        COPY_DAYS,
        FOR_YOU_DAYS,
        TIMELESS_CAP,
        TIMELESS_DAYS,
    )

    verb = "Would prune" if dry_run else "Pruned"
    print(f"{verb} {result.articles} articles:")
    print(f"  {result.copies:6} copies of a story kept elsewhere, older than {COPY_DAYS} days")
    print(f"  {result.ordinary:6} ordinary articles older than {settings.prune_after_days} days")
    print(f"  {result.for_you:6} For you recommendations older than {FOR_YOU_DAYS} days")
    print(f"  {result.timeless:6} lasting recommendations older than {TIMELESS_DAYS} days")
    print(f"  {result.over_cap:6} lasting recommendations past the newest {TIMELESS_CAP}")
    if not dry_run:
        print(f"Also {result.trends} old trends and {result.photos} photos no post needs"
              + (f"; cleared {result.ticks_cleared} Prevent prune ticks on stories with a post."
                 if result.ticks_cleared else "."))


def _top(counter, limit: int = 12) -> str:
    items = counter.most_common()
    shown = ", ".join(f"{label} {count}" for label, count in items[:limit])
    return shown + (f", ... {len(items) - limit} more" if len(items) > limit else "")


def _print_import(report) -> None:
    from hub.curator.ratings.normalise import MBFC_RELIABILITY_ORDER

    parsed, summary = report.parsed, report.summary
    print(f"{report.provider}: {parsed.seen} records read, {len(parsed.rows)} usable"
          f" ({summary.with_domain} with a domain).")
    for reason, count in parsed.skipped.items():
        print(f"  skipped {count}: {reason}")
    if parsed.duplicates:
        print(f"  {parsed.duplicates} repeated ids (the later record was kept)")
    print(f"  category:  {_top(summary.categories)}")
    print(f"  lean:      {_top(summary.leans)}")
    print(f"  factual:   {_top(summary.reliabilities)}")
    print(f"  credibility: {_top(summary.credibilities)}")
    if summary.unmapped_leans:
        print(f"  ! lean labels with no mapping (stored without a score): "
              f"{_top(summary.unmapped_leans)}")
    if summary.unmapped_reliabilities:
        print(f"  ! factual labels with no mapping (stored without a score): "
              f"{_top(summary.unmapped_reliabilities)}")
    if summary.score_ranges:
        print("  the provider's own number, by factual label:")
        order = [k for k in MBFC_RELIABILITY_ORDER if k in summary.score_ranges]
        order += [k for k in summary.score_ranges if k not in order]
        for key in order:
            count, low, high = summary.score_ranges[key]
            print(f"    {key:<15} {count:>5} outlets   {low:g} to {high:g}")
        print(f"  direction: {summary.direction}")
    if summary.label_only:
        print(f"  {summary.label_only} records have a factual label but no number "
              "(scored from the label's band alone).")
    if summary.band_pairs:
        total = sum(summary.band_pairs.values())
        noun = "label disagrees" if total == 1 else "labels disagree"
        print(f"  ! {total} {noun} with its own number (the number is used):")
        for (label, implied), count in summary.band_pairs.most_common():
            print(f"      labelled {label:<15} number says {implied:<15} {count}")
        for name, label, number, implied in summary.band_disagreements[:10]:
            print(f"      {name} | {label} | {number:g} -> {implied}")
        if total > 10:
            print(f"      ... and {total - 10} more")
    elif summary.score_ranges:
        print("  every factual label agrees with its number.")
    if report.stored is not None:
        st = report.stored
        print(f"Stored: {st.added} new, {st.updated} changed, {st.unchanged} unchanged.")
    elif report.dry_run:
        print("Dry run: nothing was written.")


def _reliability_shown(rating) -> str:
    """The band MBFC's number gives, not a label the number may contradict."""
    from hub.curator.ratings.normalise import band_for

    if rating.raw_score is not None:
        return band_for(rating.raw_score).title()
    return rating.reliability or "-"


def _print_match(match) -> None:
    print(f"{len(match.matched)} sources have ratings; {len(match.unmatched)} do not.")
    total, rated = match.total_articles, match.rated_articles
    if total:
        print(f"Stored articles: {total}; from a rated source: {rated} ({rated / total:.0%}).")
    for source, found in match.matched[:30]:
        parts = ", ".join(
            f"{m.rating.provider}: {m.rating.lean or '-'} / {_reliability_shown(m.rating)}"
            f" ({m.how})" for m in found
        )
        print(f"  + {source.name}: {parts}")
    if len(match.matched) > 30:
        print(f"  ... and {len(match.matched) - 30} more matched")
    if match.unmatched:
        print("Without a rating, most articles first:")
        for source in match.unmatched[:40]:
            print(f"  - {source.name} ({match.articles.get(source.id, 0)} articles)")
        if len(match.unmatched) > 40:
            rest = sum(match.articles.get(s.id, 0) for s in match.unmatched[40:])
            print(f"  ... and {len(match.unmatched) - 40} more ({rest} articles)")


async def _print_find(session, terms: list[str]) -> None:
    from sqlalchemy import or_, select

    from hub.curator.models import OutletRating
    from hub.curator.ratings.normalise import name_key

    keys = [(name_key(t), t.lower().strip()) for t in terms if t.strip()]
    if not keys:
        print("Give one or more words to look for, e.g.: ratings find pbs \"express news\"")
        return
    clauses = []
    for key, raw in keys:
        if key:
            clauses.append(OutletRating.name_key.icontains(key))
        clauses.append(OutletRating.domain.icontains(raw))
    rows = (await session.scalars(
        select(OutletRating).where(or_(*clauses)).order_by(OutletRating.outlet_name).limit(61)
    )).all()
    if not rows:
        print("No stored rating matches.")
    for rating in rows[:60]:
        number = f" {rating.raw_score:g}" if rating.raw_score is not None else ""
        print(f"  {rating.outlet_name} | {rating.domain or '-'} | {rating.lean or '-'} | "
              f"{_reliability_shown(rating)}{number}")
    if len(rows) > 60:
        print("  ... more than 60; use more specific words.")


async def _run_ratings(args) -> int:
    from hub.curator.ratings.aliases import AliasError
    from hub.curator.ratings.match import match_report
    from hub.curator.ratings.run import ImportRefused, import_file

    async with database.sessionmaker()() as session:
        if args.action == "find":
            await _print_find(session, args.terms)
            return 0
        if args.action == "link":
            from hub.curator.ratings.link import link_all

            try:
                result = await link_all(session)
            except AliasError as exc:
                print(exc)
                return 1
            print(f"Linked {result.linked} sources to a rating, {result.unrated} have none "
                  f"({result.changed} changed).")
            return 0
        if args.action == "match":
            try:
                _print_match(await match_report(session))
            except AliasError as exc:
                print(exc)
                return 1
            return 0
        if args.from_file is None:
            print("--from-file is required to import.")
            return 2
        try:
            report = await import_file(
                session, args.action, args.from_file, dry_run=args.dry_run, force=args.force
            )
        except ImportRefused as exc:
            print(exc)
            return 1
        _print_import(report)
        if report.stored is not None:
            from hub.curator.ratings.link import link_all

            result = await link_all(session)
            print(f"Linked {result.linked} sources to a rating, {result.unrated} have none "
                  f"({result.changed} changed).")
    return 0


async def _compare(session, args, settings) -> int:
    import statistics

    import httpx

    from hub.curator.scoring import compare_models

    models = [m.strip() for m in (args.models or "").split(",") if m.strip()]
    if not models:
        print("Give the models to try: --models qwen2.5:14b,llama3.1:8b")
        return 1
    limit = args.limit or 20
    async with httpx.AsyncClient() as client:
        result = await compare_models(session, client, settings, models, limit=limit)
    if not result.articles:
        print("No scored articles to try the models on.")
        return 1
    print(f"{len(result.articles)} articles, the same for every model. Nothing is written.\n")
    live = [t for t in result.trials if not t.skipped]
    header = f"{'now':>9}  " + "  ".join(f"{t.model[:16]:>16}" for t in live) + "  title"
    print(header)
    for n, article in enumerate(result.articles):
        was = f"{article.score.combined_score:5.1f}" if article.score else "    -"
        cells = []
        for trial in live:
            answer = trial.answers[n] if n < len(trial.answers) else None
            cells.append(f"{answer[1]:7.1f} (rel {answer[0]})" if answer else f"{'-':>16}")
        print(f"{was:>9}  " + "  ".join(f"{c:>16}" for c in cells) + f"  {article.title[:60]}")
    print()
    for trial in result.trials:
        if trial.skipped:
            print(f"{trial.model}: skipped. {trial.skipped}")
            continue
        scored = [(a, ans) for a, ans in zip(result.articles, trial.answers, strict=False) if ans]
        gaps = [abs(ans[1] - a.score.combined_score) for a, ans in scored if a.score]
        steady = trial.seconds[1:] or trial.seconds
        line = (f"{trial.model}: {len(scored)} scored, {trial.rejected} unusable replies, "
                f"{trial.errors} errors")
        if steady:
            line += f", {sum(steady) / len(steady):.1f}s per article (first answer {trial.seconds[0]:.1f}s, includes loading)"
        if gaps:
            line += f", average gap from the existing score {sum(gaps) / len(gaps):.1f} points"
        print(line)
        rated = [(ans[0], a.latest_rating.interest) for a, ans in scored if a.latest_rating]
        if len(rated) >= 3:
            try:
                r = statistics.correlation([x for x, _ in rated], [y for _, y in rated])
                print(f"    agrees with your own ratings (interest) on {len(rated)} articles: correlation {r:+.2f} (1.00 = same order)")
            except statistics.StatisticsError:
                print(f"    your ratings and this model's relevance on {len(rated)} articles do not vary, so no correlation")
    return 0


async def _score_tools(args, settings) -> int:
    import httpx

    from hub.curator.models import Article
    from hub.curator.scoring import (
        OllamaClient,
        OllamaUnavailable,
        score_article,
        scoring_status,
        unscored_reason,
    )
    from hub.curator.timeutils import format_local

    async with database.sessionmaker()() as session:
        if args.compare:
            return await _compare(session, args, settings)
        if args.status:
            st = await scoring_status(session)
            print(f"Waiting to be scored: {st.waiting}"
                  + (f" (oldest fetched {format_local(st.oldest)})" if st.oldest else ""))
            print(f"  first next run, Ollama was unavailable: {st.ollama_retry}")
            print(f"  last, the model's reply was unusable:   {st.reply_failed}")
            print(f"Not in the queue: {st.unrated} from outlets with no rating, "
                  f"{st.no_number} from outlets rated with no reliability number, "
                  f"{st.duplicates} duplicates.")
            return 0
        article = await session.get(Article, args.article)
        if article is None:
            print(f"No article {args.article}.")
            return 1
        async with httpx.AsyncClient() as client:
            try:
                kind, value = await score_article(session, OllamaClient(client, settings), article)
            except OllamaUnavailable as exc:
                print(exc)
                return 1
        if kind == "scored":
            print(f"Scored {value:.1f}: {article.title[:90]}")
            return 0
        if kind == "unrated":
            print(unscored_reason(article).text)
            return 1
        print(f"Not scored ({kind}): {str(value)[:200]}")
        return 1


async def _run(args) -> int:
    settings = get_settings()
    await database.init_db()
    try:
        if args.command == "init":
            print("Database ready: the curator's tables are in place.")
        elif args.command == "seed":
            from hub.curator.seed import seed

            async with database.sessionmaker()() as session:
                added = await seed(session, settings)
            print(f"Added {added['topics']} topics and {added['sources']} sources; "
                  f"updated {added['descriptions']} topic descriptions"
                  + (f"; turned off {added['retired']} old NewsAPI searches" if added.get("retired") else "")
                  + ".")
        elif args.command == "score" and (args.status or args.article or args.compare):
            return await _score_tools(args, settings)
        elif args.command in STAGES:
            from hub.curator.jobs import run_cycle

            if args.dry_run:
                print("Dry run: nothing will be written.")
            # "all" is what Task Scheduler runs, so it keeps to the scoring
            # window like the schedule; a single stage is asked for on purpose.
            report = await run_cycle(
                settings, stages=STAGES[args.command], dry_run=args.dry_run,
                score_limit=args.limit, window=args.command == "all",
            )
            _print_cycle(report, dry_run=args.dry_run)
        elif args.command == "email":
            return await _email(args, settings)
        elif args.command == "ratings":
            return await _run_ratings(args)
        elif args.command == "stories":
            return await _stories(args, settings)
        elif args.command == "foryou":
            return await _for_you(args, settings)
        elif args.command == "retopic":
            return await _retopic(args, settings)
        elif args.command == "prune":
            from hub.curator.jobs import run_prune

            _print_prune(await run_prune(settings, dry_run=args.dry_run), settings,
                         dry_run=args.dry_run)
    finally:
        await database.dispose()
    return 0


async def _email(args, settings) -> int:
    import httpx

    from hub.curator.email_feed import collect_email, reset_cursor

    if not settings.email_feed_url.strip():
        print("EMAIL_FEED_URL is not set: email digests are off.")
        return 1
    async with database.sessionmaker()() as session:
        if args.reset_cursor:
            await reset_cursor(session)
            print("Cursor reset: the next pull starts from the PC's first item.")
            return 0
        async with httpx.AsyncClient() as client:
            report = await collect_email(session, client, settings, dry_run=args.dry_run)
    if report.error:
        print(f"  ✗ {report.error}")
        return 1
    r = report.result
    print(f"  ✓ {report.fetched} read" + ("" if args.dry_run else f", {r.stored} new, {r.skipped} skipped"))
    return 0


async def _retopic(args, settings) -> int:
    import httpx

    from hub.curator.retopic import retopic
    from hub.curator.scoring import OllamaClient

    async with database.sessionmaker()() as session, httpx.AsyncClient() as client:
        try:
            report = await retopic(
                session, OllamaClient(client, settings), topic_name=args.topic, days=args.days,
                limit=args.limit, apply=args.apply,
            )
        except ValueError as exc:
            print(exc)
            return 1
    verb = "Moved" if report.applied else "Would move"
    print(f"Asked about {report.considered}: {report.changed} would change, "
          f"{report.unchanged} already right, {report.failed} unusable replies."
          if not report.applied else
          f"Asked about {report.considered}: {report.changed} changed, "
          f"{report.unchanged} already right, {report.failed} unusable replies.")
    for (old, new), count in report.moves.most_common():
        print(f"  {verb} {count}: {old or 'no topic'} -> {new or 'no topic'}")
    for title, old, new in report.examples:
        print(f"    {old or 'no topic'} -> {new or 'no topic'}: {title[:80]}")
    if report.stopped:
        print(f"Stopped early: {report.stopped}")
    if not report.applied and report.changed:
        print("Nothing was written. Add --apply to make these changes.")
    return 1 if report.stopped else 0


async def _stories(args, settings) -> int:
    import httpx

    from hub.curator.stories import fold_same_stories

    days = max(1, min(args.days, settings.prune_after_days))
    async with database.sessionmaker()() as session, httpx.AsyncClient() as client:
        report = await fold_same_stories(session, client, settings, days=days, dry_run=args.dry_run)
    if report.note:
        print(report.note)
    for group in report.sample:
        print(f"\n  keep  {group.kept.title[:90]}  ({group.kept.outlet})")
        for copy in group.folded:
            print(f"  {copy.similarity:4.2f}  {copy.title[:90]}  ({copy.outlet})")
    verb = "Would fold" if args.dry_run else "Folded"
    print(f"\n{verb} {report.folded} articles into {report.groups} stories from the last {days} days"
          f" (matched by {report.method}"
          + (f", threshold {settings.story_match_threshold}" if report.method == "embedding" else "") + ").")
    if args.dry_run and report.groups:
        print("Too eager? Raise STORY_MATCH_THRESHOLD in the hub's .env; missing some? Lower it.")
    return 0


def _print_for_you(r) -> None:
    if r.state == "cold":
        print(f"For you: rate {r.needed} more stories first ({r.rated} rated, {r.liked} liked).")
    elif r.state == "empty":
        print("For you: no article from this week has an embedded headline to rank.")
    else:
        print(f"For you: ranked {r.ranked} articles from {r.rated} ratings "
              f"({r.liked} liked, {r.disliked} disliked).")
    if r.embedded:
        print(f"  Embedded {r.embedded} headlines that had none.")
    if r.note:
        print(f"  {r.note}")


async def _for_you(args, settings) -> int:
    import httpx

    from hub.curator import foryou

    async with database.sessionmaker()() as session:
        if not args.report:
            async with httpx.AsyncClient() as client:
                _print_for_you(await foryou.refresh(session, client, settings))
            return 0
        result = await foryou.evaluate(session)
    if result.note:
        print(result.note)
        return 0
    print(f"Held out your {result.held_out} newest likes; learned from the other "
          f"{result.trained_on} ratings; ranked them against {result.pool} articles from this week.")
    for title, place in sorted(result.rows, key=lambda row: -row[1]):
        print(f"  {place:5.1f}  {title[:90]}")
    print(f"Median place {result.median:.0f} of 100. 50 is chance; the higher, the better it "
          "finds what you like.")
    return 0


def _hash_password() -> int:
    import getpass
    import secrets

    from hub.curator.auth import MIN_PASSWORD, hash_password

    password = getpass.getpass("New password for the curator page: ")
    if len(password) < MIN_PASSWORD:
        print(f"Use at least {MIN_PASSWORD} characters: other machines on the network can try it.")
        return 1
    if getpass.getpass("The same again: ") != password:
        print("The two did not match; nothing was made.")
        return 1
    print("\nPut these two lines in the settings (the hub's .env, or the server's env file):\n")
    print(f"CURATOR_PASSWORD_HASH={hash_password(password)}")
    print(f"CURATOR_SESSION_SECRET={secrets.token_urlsafe(32)}")
    print("\nA new secret logs every browser out; so does a new password.")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "hash-password":
        # Before settings are read: it must work with the very settings that
        # are still missing a hash, whatever else in them is unfinished.
        return _hash_password()
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    if args.command == "serve":
        import uvicorn

        problems = settings.serve_problems()
        if problems:
            for problem in problems:
                print(problem)
            return 1
        uvicorn.run(
            "hub.curator.web:app",
            host=settings.curator_host,
            port=settings.curator_port,
            log_level=settings.log_level.lower(),
        )
        return 0
    # Windows consoles default to a code page that cannot print "✓".
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    return asyncio.run(_run(args))
