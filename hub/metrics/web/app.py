"""The dashboard and admin pages: ``python -m hub.metrics.web`` (a container of its own).

Reached from the home network and WireGuard, like the curator, so it always asks for a
password (``auth``; the curator's design) and refuses to start without one
(``Settings.web_problems``). ``_allowed_host`` refuses a Host it does not know (a DNS-rebinding
page) and a POST from another site. Reads the metrics database; writes only the admin page's
own tables (``app_secret`` through ``vault``, ``pull_request``). The puller is another process
and picks both up from the database.
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from hub.core import mount

from .. import auth, vault
from .. import eras as era_rules
from .. import shows as show_rules
from ..config import Settings
from ..curator_client import CuratorClient, CuratorError
from ..db import make_engine
from ..insights import abtests, brief
from ..insights import comments as cm
from ..insights import emotions as insight_emotions
from ..insights import posts as ps
from ..insights import text as insight_text
from ..insights import youtube as yti
from ..posting_client import PostingClient, PostingError
from ..schedule import next_run
from ..youtube.client import YouTubeClient, YouTubeError
from . import charts
from . import queries as q

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
#: Reached without logging in: the login itself, its stylesheet, and Docker's health check.
OPEN_PATHS = {"/login", "/healthz"}
KIND_NAMES = {"short": "Shorts", "video": "Videos", "live": "Live streams"}
KIND_ONE = {"short": "Short", "video": "Video", "live": "Live stream"}
KIND_SLOTS = {"short": 1, "video": 2, "live": 3}
SOURCE_NAMES = {
    "YT_SEARCH": "YouTube search", "SUBSCRIBER": "Subscribers' feeds", "RELATED_VIDEO": "Suggested videos",
    "EXT_URL": "Other websites", "SHORTS": "Shorts feed", "YT_CHANNEL": "Channel pages", "BROWSE": "Browse features",
    "PLAYLIST": "Playlists", "NO_LINK_OTHER": "Direct or unknown", "NOTIFICATION": "Notifications", "YT_OTHER_PAGE": "Other YouTube pages",
    "END_SCREEN": "End screens", "ANNOTATION": "Annotations", "CAMPAIGN_CARD": "Campaign cards", "HASHTAGS": "Hashtag pages",
    "SOUND_PAGE": "Sound pages", "LIVE_REDIRECT": "Live redirects", "PRODUCT_PAGE": "Product pages", "ADVERTISING": "Ads",
    "VIDEO_REMIXES": "Remixes", "SHORTS_CONTENT_LINKS": "Links in Shorts", "IMMERSIVE_LIVE": "Live feed",
}


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def create_app(settings: Settings, *, engine: AsyncEngine | None = None,
               youtube_transport: httpx.AsyncBaseTransport | None = None,
               posting_transport: httpx.AsyncBaseTransport | None = None,
               curator_transport: httpx.AsyncBaseTransport | None = None) -> FastAPI:
    """The app. Tests pass their own engine and fake Google / posting app."""
    engine = engine or make_engine(settings)
    tz = settings.tz

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await engine.dispose()

    app = FastAPI(title="CypherMetrics", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    throttle = auth.LoginThrottle()

    def local(when: datetime | None, fmt: str = "full") -> str:
        """A stored (naive UTC) time on the operator's clock. No %-I: it is glibc-only."""
        if not when:
            return "–"
        t = when.replace(tzinfo=UTC).astimezone(tz)
        hour = t.hour % 12 or 12
        clock = f"{hour}:{t.minute:02d} {'am' if t.hour < 12 else 'pm'}"
        if fmt == "date":
            return f"{t:%b} {t.day}, {t.year}"
        return f"{t:%b} {t.day}, {clock} {t.tzname()}"

    def day(d) -> str:
        return f"{d:%b} {d.day}, {d.year}" if d else "–"  # None, or nothing found by a template filter

    def duration(seconds: int | None) -> str:
        if seconds is None:
            return "–"
        m, s = divmod(int(seconds), 60)
        h, m = divmod(m, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

    env = templates.env
    env.filters.update(compact=charts.compact, full=charts.full, local=local, day=day, duration=duration,
                       source_name=lambda k: SOURCE_NAMES.get(k, k.replace("_", " ").capitalize()))
    def static_url(name: str) -> str:
        """/static/<name>?v=<file's mtime>: a pull that changes a file changes its address, so a
        browser never keeps the old stylesheet after an update (the curator's lesson)."""
        try:
            version = int((HERE / "static" / name).stat().st_mtime)
        except OSError:
            version = 0
        return mount.url(f"/static/{name}?v={version}")

    env.globals.update(KIND_NAMES=KIND_NAMES, KIND_ONE=KIND_ONE, KIND_SLOTS=KIND_SLOTS, UNITS=q.UNITS, PERIODS=q.PERIODS, static_url=static_url, ROOT=mount.ROOT,
                       ERA_KINDS=era_rules.KINDS, POSTING_URL=settings.posting_app_url.rstrip("/"),
                       CURATOR_URL=settings.curator_app_url.rstrip("/"), ADJ=insight_emotions.ADJECTIVES)

    # ---- guards --------------------------------------------------------------

    def logged_in(request: Request) -> bool:
        return auth.session_valid(request.cookies.get(auth.COOKIE_NAME), settings.metrics_session_secret.strip(),
                                  settings.metrics_password_hash, time.time())

    # Registered first so it runs second: a wrong Host is refused before it is asked to log in.
    @app.middleware("http")
    async def _login_required(request: Request, call_next):
        path = mount.route_path(request)
        if path in OPEN_PATHS or path.startswith("/static/") or logged_in(request):
            return await call_next(request)
        if request.method in ("GET", "HEAD"):
            here = path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(mount.url(f"/login?{urlencode({'next': mount.url(here)})}"), status_code=303)
        return PlainTextResponse("Log in first.", status_code=401)  # a redirected POST would lose its form

    @app.middleware("http")
    async def _allowed_host(request: Request, call_next):
        claimed = (request.headers.get("host") or "").strip().lower()
        try:
            host = urlsplit(f"//{claimed}").hostname
        except ValueError:
            host = None
        if host not in LOCAL_HOSTS and claimed not in settings.allowed_hosts:
            return PlainTextResponse("This page only answers on localhost or METRICS_ALLOWED_HOSTS.", status_code=403)
        if request.method == "POST":
            origin = request.headers.get("origin") or request.headers.get("referer")
            if origin is not None:
                try:
                    same = urlsplit(origin).netloc.lower() == claimed
                except ValueError:
                    same = False
                if not same:
                    return PlainTextResponse("Cross-site request refused.", status_code=403)
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Content-Security-Policy",
                                    "default-src 'self'; img-src 'self' data:; style-src 'self'; style-src-attr 'unsafe-inline'; script-src 'self'; "
                                    "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        return response

    def safe_next(value: Any) -> str:
        value = str(value or "/")
        return value if value.startswith("/") and not value.startswith("//") and "\\" not in value else "/"

    def redirect(where: str, **flash: str) -> RedirectResponse:
        # The message goes before any #anchor: after it, it was part of the fragment and the
        # page never saw it ("/admin#keys?error=...").
        where, _, anchor = where.partition("#")
        if flash:
            where += ("&" if "?" in where else "?") + urlencode({k: v for k, v in flash.items() if v})
        return RedirectResponse(mount.url(where + (f"#{anchor}" if anchor else "")), status_code=303)

    def page(request: Request, name: str, http_status: int = 200, **context: Any) -> HTMLResponse:
        context.setdefault("msg", request.query_params.get("msg"))
        context.setdefault("error", request.query_params.get("error"))
        context.setdefault("nav", name.removesuffix(".html"))
        return templates.TemplateResponse(request, name, context, status_code=http_status)

    # ---- login ----------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        return PlainTextResponse("ok")

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        back = safe_next(request.query_params.get("next"))
        if logged_in(request):
            return redirect(back)
        return page(request, "login.html", next=back)

    @app.post("/login")
    async def login(request: Request):
        form = await request.form()
        back = safe_next(form.get("next"))
        address = request.client.host if request.client else "unknown"
        if wait := throttle.wait_seconds(address):
            minutes = max(1, round(wait / 60))
            return redirect(f"/login?{urlencode({'next': back})}",
                            error=f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}.")
        password = str(form.get("password") or "")
        # scrypt is slow on purpose; off the event loop so other pages carry on.
        if not await asyncio.to_thread(auth.verify_password, password, settings.metrics_password_hash):
            throttle.failed(address)
            log.warning("Wrong password for the dashboard from %s", address)
            return redirect(f"/login?{urlencode({'next': back})}", error="Wrong password.")
        throttle.succeeded(address)
        response = redirect(back)
        response.set_cookie(auth.COOKIE_NAME,
                            auth.make_session(settings.metrics_session_secret.strip(), settings.metrics_password_hash, time.time()),
                            max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
                            secure=request.url.scheme == "https", path="/")
        return response

    @app.post("/logout")
    async def logout():
        response = redirect("/login", msg="Logged out.")
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        return response

    # ---- dashboard ----------------------------------------------------------------

    def era_dates(e: era_rules.Era) -> str:
        return f"{day(e.start)} – {day(e.end) if e.end else 'still going'}"

    def views_chart(w: q.Window, daily: dict, kinds: list[str], chart_id: str,
                    eras: list[era_rules.Era] = (), by: str = "") -> charts.LineChart:
        unit, spans = q.buckets(w, by)
        labels, short = q.bucket_labels(unit, spans)
        series = [charts.Series(KIND_NAMES.get(k, k), KIND_SLOTS.get(k, 3), q.bucketed(daily, spans, k)) for k in kinds]
        chart = charts.LineChart(f"Views per {unit}", labels, series, unit="views", short_labels=short, id=chart_id)
        annotate(chart, spans, eras)
        return chart

    def make_link(path: str, params):
        def link(**changes) -> str:
            """This page's address with some values changed (None removes one)."""
            merged = {k: v for k, v in params.items() if k not in changes}
            merged.update({k: v for k, v in changes.items() if v not in (None, "")})
            return mount.url(path + ("?" + urlencode(merged) if merged else ""))
        return link

    def annotate(chart: charts.LineChart, spans: list, eras: list[era_rules.Era]) -> None:
        """Breaks as shaded bands, eras as a strip under the axis, both on the chart's own points."""
        if not eras or not spans:
            return
        first, last = spans[0][0], spans[-1][1]

        def index(d) -> int:
            return next((i for i, (_, b) in enumerate(spans) if b >= d), len(spans) - 1)

        for e in eras:
            if not e.overlaps(first, last):
                continue
            x1, x2 = chart.span(index(max(e.start, first)), index(min(e.end or last, last)))
            mark = {"x1": x1, "x2": x2, "name": e.name, "dates": era_dates(e)}
            (chart.bands if e.kind == "break" else chart.strip).append(mark)
        notes = []
        for a, b in spans:
            here = [e for e in eras if e.overlaps(a, b)]
            names = [e.name for e in here if e.kind == "era"] + [f"Break: {e.name}" for e in here if e.kind == "break"]
            notes.append(" · ".join(names))
        chart.notes = notes if any(notes) else []

    async def chosen_window(params, eras: list[era_rules.Era], first, last) -> tuple[str, q.Window | None, era_rules.Era | None]:
        """The page's window: an era (?era=<id>) if one is chosen and known, else the period."""
        era = next((e for e in eras if str(e.id) == params.get("era", "")), None)
        if era is not None:
            return "era", q.era_window(era, first, last), era
        key = q.period_key(params.get("period"))
        return key, q.window(key, first, last), None

    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request):
        by = q.unit_key(request.query_params.get("by"))
        async with engine.connect() as conn:
            yt = await q.youtube_account(conn)
            eras = await era_rules.all_eras(conn)
            key, w, era = await chosen_window(request.query_params, eras, yt["first_day"] if yt else None,
                                              yt["last_day"] if yt else None)
            totals = await q.youtube_totals(conn, yt["id"], w) if yt else q.Totals()
            before = await q.youtube_totals(conn, yt["id"], w.previous) if yt and w and w.previous else None
            chart = None
            if yt and w:
                kinds = [k for k in KIND_NAMES if k != "live" or totals.by_kind.get("live")]
                chart = views_chart(w, await q.youtube_daily(conn, yt["id"], w), kinds, "views", eras, by)
            videos = await q.youtube_videos(conn, yt["id"], w) if yt else []
            top = sorted((v for v in videos if v["views"]), key=lambda v: -v["views"])[:10]
            accounts = await q.platform_accounts(conn)
            # The posting platforms run to today, not to the last day YouTube reported.
            _, pw, _ = posts_window(request.query_params, eras, await q.first_post_day(conn, tz))
            follow = await q.followers(conn, accounts, pw.start - timedelta(days=1))
            posted = await ps.load_posts(conn, ps.local_day_start(pw.start, tz), ps.local_day_start(pw.end + timedelta(days=1), tz), tz)
            earlier = (await ps.load_posts(conn, ps.local_day_start(pw.previous.start, tz), ps.local_day_start(pw.start, tz), tz)
                       if pw.previous else [])
            status = await q.pull_status(conn)
        # Small trends: by day for a month or less, else by week (or the unit chosen above the chart).
        unit, spans = q.buckets(pw, by or ("day" if pw.days <= 31 else "week" if pw.days <= 730 else "month"))
        social = []
        for name in q.platform_order(list(accounts)):
            points = follow.get(name, [])
            mine = [r for r in posted if r.platform == name]
            daily = {d: {"v": v} for d, v in ps.by_day(mine, "interactions").items()}
            interactions = q.bucketed(daily, spans, "v")
            held = [v for v in q.bucket_last(points, spans) if v is not None]
            social.append({"platform": name, "now": points[-1][1] if points else None,
                           "change": points[-1][1] - points[0][1] if len(points) > 1 else None,
                           "since": points[0][0] if points else None, "spark": charts.sparkline(held),
                           "posts": len(mine), "read": sum(1 for r in mine if r.read),
                           "interactions": ps.total(r.interactions for r in mine),
                           # Same shape as the follower change: now against the same number of days before.
                           "interaction_change": (ps.total(r.interactions for r in mine) or 0) - (ps.total(
                               r.interactions for r in earlier if r.platform == name) or 0) if pw.previous else None,
                           "interaction_spark": charts.sparkline(interactions) if any(interactions) else ""})
        return page(request, "overview.html", period=key, w=w, yt=yt, totals=totals, before=before, chart=chart,
                    top=top, social=social, status=status, eras=eras, era=era, by=by, unit=unit, pw=pw,
                    link=make_link("/", request.query_params), extra=("&by=" + by) if by else "")

    @app.get("/videos", response_class=HTMLResponse)
    async def videos(request: Request):
        params = request.query_params
        kind = params.get("kind") if params.get("kind") in KIND_NAMES else ""
        sort = params.get("sort") if params.get("sort") in ("views", "lifetime", "published") else "views"
        async with engine.connect() as conn:
            yt = await q.youtube_account(conn)
            eras = await era_rules.all_eras(conn)
            key, w, era = await chosen_window(params, eras, yt["first_day"] if yt else None, yt["last_day"] if yt else None)
            rows = await q.youtube_videos(conn, yt["id"], w) if yt else []
            labels = await show_rules.video_shows(conn, yt["id"]) if yt else {}
            show_list = await show_rules.all_shows(conn)
        for r in rows:
            r["show"] = labels[r["id"]].name if r["id"] in labels else None
        show = next((sh for sh in show_list if str(sh.id) == params.get("show", "")), None)
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        if show:
            rows = [r for r in rows if r["show"] == show.name]
        order = {"views": lambda r: (-r["views"], -(r["lifetime_views"] or 0)),
                 "lifetime": lambda r: -(r["lifetime_views"] or 0),
                 "published": lambda r: -(r["published"].timestamp() if r["published"] else 0)}[sort]
        rows.sort(key=order)
        detailed = sum(1 for r in rows if r["detail_at"])
        return page(request, "videos.html", period=key, w=w, rows=rows, kind=kind, sort=sort, detailed=detailed, yt=yt,
                    eras=eras, era=era, show=show, shows=show_list if labels else [])

    @app.get("/videos/{key}", response_class=HTMLResponse)
    async def video(request: Request, key: str):
        period = request.query_params.get("period") or "all"
        period = q.period_key(period)
        by = q.unit_key(request.query_params.get("by"))
        async with engine.connect() as conn:
            yt = await q.youtube_account(conn)
            v = await q.youtube_video(conn, yt["id"], key) if yt else None
            if v is None:
                return page(request, "missing.html", 404, nav="videos", what="That video is not in the metrics database.")
            eras = await era_rules.all_eras(conn)
            w = q.window(period, v["first_day"], v["last_day"])
            totals = await q.youtube_totals(conn, yt["id"], w, item_id=v["id"])
            chart = views_chart(w, await q.youtube_daily(conn, yt["id"], w, item_id=v["id"]), [v["kind"]], "video", eras, by) if w else None
            shares = await q.video_shares(conn, v["key"], tz)
            comment_count = await q.video_comment_count(conn, v["id"])
            opening = typical = None
            if v["curve"]:
                curve = [(float(p.elapsed_ratio), float(p.audience_watch_ratio)) for p in v["curve"] if p.audience_watch_ratio is not None]
                opening = yti.opening_hold(curve, v["kind"], v["duration"])
                if opening:
                    today = ps.to_local(now_utc(), tz).date()
                    typical = yti.opening_table(await q.retention_curves(conn, yt["id"]), await q.video_metrics(conn, yt["id"]),
                                                v["kind"], today)
            whole = q.window("all", v["first_day"], v["last_day"])
            life = await q.youtube_daily(conn, yt["id"], whole, item_id=v["id"]) if shares and whole else {}
        for share in shares:
            share["before"], share["after"] = q.around(life, share["day"])
            # Google has not reported all three days yet: the figure is so far, not final.
            share["partial"] = v["last_day"] is None or share["day"] + timedelta(days=2) > v["last_day"]
        if chart is not None and shares and w:
            _, spans = q.buckets(w, by)
            for share in shares:
                i = next((j for j, (a, b) in enumerate(spans) if a <= share["day"] <= b), None)
                if i is None:
                    continue
                said = "Shared on " + ", ".join(p.capitalize() for p in share["platforms"])
                chart.marks.append({"x": chart.x(i), "name": f"{said}, {share['day']:%b} {share['day'].day}"})
                notes = chart.notes or [""] * len(chart.labels)
                notes[i] = " · ".join(n for n in (notes[i], said) if n)
                chart.notes = notes
        sources = charts.bars([charts.Bar(SOURCE_NAMES.get(s.source_type, s.source_type), float(s.views or 0)) for s in v["sources"]])
        sites = charts.bars([charts.Bar(s.referrer, float(s.views or 0)) for s in v["sites"]])
        terms = charts.bars([charts.Bar(t.term, float(t.views or 0)) for t in v["terms"]])
        retention = None
        if v["curve"]:
            retention = charts.LineChart(
                "Audience still watching", [f"{float(p.elapsed_ratio) * 100:.0f}% through" for p in v["curve"]],
                [charts.Series("Still watching (% of starting audience)", 1,
                               [round(float(p.audience_watch_ratio or 0) * 100, 1) for p in v["curve"]])],
                unit="%", places=1, id="retention", short_labels=[f"{float(p.elapsed_ratio) * 100:.0f}%" for p in v["curve"]])
        return page(request, "video.html", nav="videos", v=v, period=period, w=w, totals=totals, chart=chart, shares=shares,
                    sources=sources, sites=sites, terms=terms, retention=retention, by=by, opening=opening, typical=typical,
                    comment_count=comment_count,
                    EARLY_RATIO=yti.EARLY_RATIO,
                    link=make_link("/videos/" + v["key"], request.query_params), extra=("&by=" + by) if by else "")

    @app.get("/posts", response_class=HTMLResponse)
    async def posts(request: Request):
        """The posting app's posts: how they did, and what works (moved from the posting app).
        No list of posts: the operator reads those in the database."""
        params = request.query_params
        filters = ps.parse_filters(params)
        metric = params.get("metric") if params.get("metric") in ps.METRICS else "interactions"
        by = q.unit_key(params.get("by"))
        timing = params.get("timing") if params.get("timing") in ps.TIMING else ps.DEFAULT_TIMING
        fview = "total" if params.get("followers") == "total" else "change"
        async with engine.connect() as conn:
            eras = await era_rules.all_eras(conn)
            accounts = await q.platform_accounts(conn)
            names = q.platform_order(list(accounts))
            platform = filters.platform if filters.platform in accounts else ""
            key, w, era = posts_window(params, eras, await q.first_post_day(conn, tz))
            since, until = ps.local_day_start(w.start, tz), ps.local_day_start(w.end + timedelta(days=1), tz)
            first_day = (w.previous.start if w.previous else w.start) - timedelta(days=ps.FOLLOWER_STALE_DAYS + 1)
            follow = await q.followers(conn, {n: a for n, a in accounts.items() if not platform or n == platform}, first_day)

            async def scored(a, b) -> tuple[list[ps.PostRow], list[ps.PostRow]]:
                """(every platform's row, the posts): with no platform chosen, a post sent to five
                platforms is one post in the second list and five rows in the first."""
                raw = await ps.scored_posts(conn, a, b, tz, platform)
                ps.attach_followers(raw, follow)
                return raw, (raw if platform else ps.merge_cross_posts(raw))

            raw, rows = await scored(since, until)
            before = None
            if w.previous:
                _, prior = await scored(ps.local_day_start(w.previous.start, tz), since)
                before = ps.totals(ps.narrow(prior, filters))
            # When to post, how fast posts gather their numbers and how often to post are read over a
            # long stretch up to now, not over the days chosen above.
            now_end = ps.local_day_start(ps.to_local(now_utc(), tz).date() + timedelta(days=1), tz)
            days = ps.TIMING[timing][1]
            timing_rows, timing_raw, too_young = await ps.load_timing(conn, now_end, tz, days, platform)
            pace_readings = await ps.checkpoint_readings(conn, now_end - timedelta(days=days) if days else None, now_end)
        follow = {n: [p for p in pts if p[0] >= w.start - timedelta(days=1)] for n, pts in follow.items()}
        if platform:
            pace_readings = {k: v for k, v in pace_readings.items() if v[0] == platform}

        def view(*skip: str) -> list[ps.PostRow]:
            # Each widget leaves out its own filter, so clicking a bar does not collapse its own chart.
            return ps.narrow(rows, filters.without(*skip))

        shown = view()
        table = ps.reasons_table(shown)
        current = ps.totals(shown)
        changes = {k: ps.change(current[k], before[k]) for k in current} if before else {}
        follow_change = sum(p[-1][1] - p[0][1] for p in follow.values() if len(p) > 1) if any(len(p) > 1 for p in follow.values()) else None
        follow_now = sum(p[-1][1] for p in follow.values() if p) if any(follow.values()) else None

        unit, spans = q.buckets(w, by)
        labels, short = q.bucket_labels(unit, spans)
        if metric == "per_k":
            num, den = ps.by_day_ratio(shown)
            nums = q.bucketed({d: {"v": v} for d, v in num.items()}, spans, "v")
            dens = q.bucketed({d: {"v": v} for d, v in den.items()}, spans, "v")
            values = [round(n / d * 1000, 2) if d else 0 for n, d in zip(nums, dens, strict=True)]
            title = f"Interactions per 1,000 followers, per {unit}, by the day posts went out"
        else:
            daily = {d: {"v": v} for d, v in ps.by_day(shown, metric).items()}
            values = q.bucketed(daily, spans, "v")
            title = f"{ps.METRIC_NAMES[metric]} per {unit}, by the day posts went out"
        chart = charts.LineChart(title, labels, [charts.Series(ps.METRIC_NAMES[metric], 1, values)],
                                 unit="per 1,000 followers" if metric == "per_k" else metric.lower(),
                                 places=2 if metric == "per_k" else 0, short_labels=short, id="posts")
        annotate(chart, spans, eras)
        mix = charts.StackChart(
            f"Interactions per {unit}, by kind", labels,
            [charts.Series(ps.METRIC_NAMES[m], i + 1, q.bucketed({d: {"v": v} for d, v in ps.by_day(shown, m).items()}, spans, "v"))
             for i, m in enumerate(ps.MIX)], short_labels=short, id="mix")
        ranked = sorted((r for r in shown if r.score is not None), key=lambda r: -r.score)
        best_quarter = ranked[: max(1, -(-len(ranked) // 4))] if ranked else []
        sentiment_rows = view("sentiment")
        tones = {t: sum(1 for r in sentiment_rows if r.features.sentiment_label == t) for t in ("positive", "neutral", "negative")}
        # One line: the followers of every platform added together (or of the one chosen). A count is
        # a level, not an amount, so each platform contributes its count at the end of the day / week /
        # month ..., and a platform counts from its first reading. "Change" is each bucket's net gain:
        # worked out per platform and then added, and only where a platform has a reading in both that
        # bucket and the one before -- so a platform whose counts start later is not a sudden "+188".
        ends = [q.bucket_last(follow.get(name, []), spans) for name in names]
        if fview == "change":
            points = [(spans[i], sum(e[i] - e[i - 1] for e in ends if e[i] is not None and e[i - 1] is not None))
                      for i in range(1, len(spans)) if any(e[i] is not None and e[i - 1] is not None for e in ends)]
        else:
            points = [(span, sum(v for v in at if v is not None)) for span, *at in zip(spans, *ends, strict=True)
                      if any(v is not None for v in at)] if ends else []
        follower_chart = None
        if len(points) > (0 if fview == "change" else 1):
            f_labels, f_short = q.bucket_labels(unit, [sp for sp, _ in points])
            who = f"{platform.capitalize()} followers" if platform else "Followers, all platforms"
            follower_chart = charts.LineChart(
                who + (f", gained per {unit}" if fview == "change" else ""), f_labels,
                [charts.Series("Net new followers" if fview == "change" else who, 1, [v for _, v in points])],
                unit="new followers" if fview == "change" else "followers", id="followers", short_labels=f_short)
        follow_first = min((p[0][0] for p in follow.values() if p), default=None)
        link = make_link("/posts", params)
        extra = ("&platform=" + platform if platform else "") + ("&metric=" + metric if metric != "interactions" else "") \
            + ("&by=" + by if by else "") + ("&timing=" + timing if timing != ps.DEFAULT_TIMING else "")
        times = ps.best_times(ps.narrow(timing_rows, filters.without("weekday", "hour")))
        everything = view("tag", "topic")

        return page(request, "posts.html", period=key, w=w, era=era, eras=eras, names=names, platform=platform,
                    filters=filters, metric=metric, link=link, extra=extra, by=by, unit=unit,
                    current=current, before=before, changes=changes,
                    follow_now=follow_now, follow_change=follow_change, chart=chart, mix=mix,
                    spikes=ps.detect_spikes(shown, metric),
                    platforms=ps.platform_bars(ps.narrow(raw, filters)), formats=ps.format_bars(view("format")),
                    opening=ps.thread_opening(view("format")),
                    emotion_rows=ps.emotion_bars(view("emotion")), examples=ps.emotion_examples(view("emotion")),
                    emotions_on=insight_emotions.available(), tones=tones, times=times, timing=timing, timing_young=too_young,
                    TIMING=ps.TIMING, works=table, boards=ps.leaderboards(view("tag", "topic")),
                    tag_options=ps.tag_options(everything), topic_options=ps.topic_options(everything),
                    pace=ps.pace(pace_readings), CHECKPOINTS=ps.CHECKPOINTS,
                    frequency=ps.frequency(ps.narrow(timing_raw, filters.without("weekday", "hour"))),
                    words=insight_text.word_cloud([(r.text, r.sentiment) for r in ps.narrow(best_quarter, filters.without("word"))], limit=30),
                    counts={"posts": len(shown), "read": sum(1 for r in shown if r.read), "unscored": sum(1 for r in shown if r.score is None),
                            "followed": sum(1 for r in shown if r.k_den)},
                    follower_chart=follower_chart, follow_first=follow_first, fview=fview, FEATURES=insight_text.FEATURE_TITLES,
                    WEEKDAYS=brief.WEEKDAYS, hour_label=brief.hour_label, METRIC_NAMES=ps.METRIC_NAMES,
                    BAND_HOURS=insight_text.BAND_HOURS, MIN_GROUP=insight_text.MIN_GROUP, BASELINE_DAYS=ps.BASELINE_DAYS)

    # ---- video insights: retention overall, length, titles --------------------------------

    async def video_rows(params) -> tuple[str, date, list[dict[str, Any]], dict[int, list], dict | None]:
        """The videos published in the chosen period (all time unless chosen), their curves, the account.
        These pages open on all time: a few weeks of videos is too few to say anything about."""
        key = q.period_key(params.get("period")) if params.get("period") else "all"
        today = ps.to_local(now_utc(), tz).date()
        days = q.PERIODS[key][1]
        async with engine.connect() as conn:
            yt = await q.youtube_account(conn)
            videos = await q.video_metrics(conn, yt["id"]) if yt else []
            curves = await q.retention_curves(conn, yt["id"]) if yt else {}
            labels = await show_rules.video_shows(conn, yt["id"]) if yt else {}
        for v in videos:
            v["show"] = labels[v["id"]].name if v["id"] in labels else None
        if days:
            videos = [v for v in videos if v["published"] and v["published"].date() >= today - timedelta(days=days)]
        return key, today, [v for v in videos if v["kind"] in yti.KINDS], curves, yt

    @app.get("/retention", response_class=HTMLResponse)
    async def retention_page(request: Request):
        key, today, videos, curves, yt = await video_rows(request.query_params)
        overall = yti.aggregate_retention(curves, videos)
        curve_charts = {}
        for kind, agg in overall.items():
            pts = agg["points"]
            curve_charts[kind] = charts.LineChart(
                f"{yti.KIND_NAMES[kind]}: audience still watching", [f"{p['ratio'] * 100:.0f}% through" for p in pts],
                [charts.Series("The audience (weighted by views)", KIND_SLOTS[kind], [round(p["audience"], 1) for p in pts]),
                 charts.Series("The typical video", 4, [round(p["typical"], 1) for p in pts])],
                unit="%", places=1, id=f"retention-{kind}", short_labels=[f"{p['ratio'] * 100:.0f}%" for p in pts])
        lengths = {k: yti.length_effects(videos, k, today) for k in yti.KINDS}
        counts = {k: sum(1 for v in videos if v["kind"] == k) for k in yti.KINDS}
        openings = {k: o for k in yti.KINDS if (o := yti.opening_table(curves, videos, k, today))}
        return page(request, "retention.html", nav="retention", period=key, yt=yt, overall=overall, curve_charts=curve_charts,
                    openings=openings, EARLY_RATIO=yti.EARLY_RATIO,
                    lengths={k: v for k, v in lengths.items() if v}, counts=counts, KINDS=yti.KINDS, KIND_LONG=yti.KIND_NAMES,
                    METRICS=yti.METRICS, SHORT=yti.SHORT_METRICS, MIN_VIEWS=yti.MIN_VIEWS, MIN_IMPRESSIONS=yti.MIN_IMPRESSIONS, MIN_VIDEOS=yti.MIN_VIDEOS,
                    MIN_GROUP=yti.MIN_GROUP, duration=duration)

    @app.get("/titles", response_class=HTMLResponse)
    async def titles_page(request: Request):
        key, today, videos, _, yt = await video_rows(request.query_params)
        # One kind at a time (videos unless chosen): the kinds are never compared with each other.
        kind = request.query_params.get("kind") if request.query_params.get("kind") in yti.KINDS else "video"
        result = yti.analyse_titles(videos, kind, today)
        counts = {k: sum(1 for v in videos if v["kind"] == k) for k in yti.KINDS}
        return page(request, "titles.html", nav="titles", period=key, yt=yt, result=result, kind=kind,
                    counts=counts, KINDS=yti.KINDS, KIND_LONG=yti.KIND_NAMES, METRICS=yti.METRICS, SHORT=yti.SHORT_METRICS,
                    MIN_VIEWS=yti.MIN_VIEWS, MIN_IMPRESSIONS=yti.MIN_IMPRESSIONS, MIN_VIDEOS=yti.MIN_VIDEOS, MIN_GROUP=yti.MIN_GROUP)

    def posts_window(params, eras: list[era_rules.Era], first: date | None = None) -> tuple[str, q.Window, era_rules.Era | None]:
        """The Posts page's days: an era (?era=), or a period ending today (posts are not bound
        to the last day YouTube reported). "All time" starts at ``first``, the first post stored."""
        today = ps.to_local(now_utc(), tz).date()
        era = next((e for e in eras if str(e.id) == params.get("era", "")), None)
        if era is not None:
            return "era", q.Window("era", era.start, min(era.end or today, today), era.name), era
        key = q.period_key(params.get("period"))
        days = q.PERIODS[key][1]
        if days is None:
            return key, q.Window(key, min(first or today, today), today), None
        return key, q.Window(key, today - timedelta(days=days - 1), today), None

    @app.get("/brief", response_class=HTMLResponse)
    async def brief_list(request: Request):
        async with engine.connect() as conn:
            first = (await conn.execute(text(
                "SELECT MIN(c.published_at) FROM content_item c JOIN account a ON a.id = c.account_id "
                "WHERE a.external_id LIKE 'posting:%'"))).scalar()
            weeks = brief.completed_weeks(now_utc(), tz, first)
            latest = None
            if weeks:
                follow = await q.followers(conn, await q.platform_accounts(conn), weeks[0] - timedelta(days=1))
                latest = await brief.build(conn, weeks[0], tz, now_utc(), follow)
        return page(request, "brief_list.html", nav="brief", weeks=[(wk, brief.week_label(wk)) for wk in weeks], latest=latest)

    @app.get("/brief/{monday}", response_class=HTMLResponse)
    async def brief_week(request: Request, monday: str):
        try:
            week = brief.monday_of(date.fromisoformat(monday))
        except ValueError:
            return page(request, "missing.html", 404, nav="brief", what="That is not a week.")
        async with engine.connect() as conn:
            accounts = await q.platform_accounts(conn)
            follow = await q.followers(conn, accounts, week - timedelta(days=1))
            data = await brief.build(conn, week, tz, now_utc(), follow)
        this_week = brief.monday_of(ps.to_local(now_utc(), tz).date())
        return page(request, "brief.html", nav="brief", b=data,
                    in_progress=week >= this_week, prev_week=week - brief.WEEK,
                    next_week=week + brief.WEEK if week + brief.WEEK <= this_week else None)

    # ---- eras -----------------------------------------------------------------

    async def era_page(request: Request, form: dict | None = None, problems: list[str] | None = None, http_status: int = 200):
        async with engine.connect() as conn:
            eras = await era_rules.all_eras(conn)
            yt = await q.youtube_account(conn)
            rows = []
            for e in eras:
                w = q.era_window(e, yt["first_day"], yt["last_day"]) if yt else None
                t = await q.youtube_totals(conn, yt["id"], w) if yt and w else q.Totals()
                uploads = (await conn.execute(text(
                    "SELECT COUNT(*) FROM content_item WHERE account_id = :a AND published_at >= :s AND published_at < :e"),
                    {"a": yt["id"], "s": e.start, "e": (e.end or date.max - timedelta(days=1)) + timedelta(days=1)})).scalar() if yt else 0
                rows.append({"era": e, "w": w, "t": t, "uploads": uploads, "dates": era_dates(e),
                             "per_day": t.views / w.days if w else None,
                             "shorts": t.by_kind.get("short", 0) / t.views * 100 if t.views else None})
        editing = None
        if form is None and request.query_params.get("edit"):
            editing = next((e for e in eras if str(e.id) == request.query_params["edit"]), None)
            if editing:
                form = {"id": editing.id, "kind": editing.kind, "name": editing.name, "start": editing.start.isoformat(),
                        "end": editing.end.isoformat() if editing.end else "", "note": editing.note}
        return page(request, "eras.html", http_status, rows=rows, form=form or {"kind": request.query_params.get("kind", "era")},
                    problems=problems or [], yt=yt)

    @app.get("/eras", response_class=HTMLResponse)
    async def eras_page(request: Request):
        return await era_page(request)

    async def era_form(request: Request, editing: int | None):
        form = {k: str(v) for k, v in (await request.form()).items()}
        form["id"] = editing
        kind, name, note = form.get("kind", ""), form.get("name", ""), form.get("note", "")
        try:
            start, end = era_rules.parse_day(form.get("start")), era_rules.parse_day(form.get("end"))
        except ValueError as exc:
            return await era_page(request, form, [str(exc)], 400)
        async with engine.begin() as conn:
            if editing is not None and not (await conn.execute(text("SELECT 1 FROM era WHERE id = :id"), {"id": editing})).first():
                return redirect("/eras", error="That era no longer exists.")
            others = await era_rules.all_eras(conn)
            if problems := era_rules.problems(kind, name, start, end, note, others, editing):
                return await era_page(request, form, problems, 400)
            await era_rules.save(conn, kind, name, start, end, note, now_utc(), editing)
        return redirect("/eras", msg=f"Saved the {era_rules.KINDS[kind].lower()} “{name.strip()}”.")

    @app.post("/eras")
    async def add_era(request: Request):
        return await era_form(request, None)

    @app.post("/eras/{era_id}")
    async def edit_era(request: Request, era_id: int):
        return await era_form(request, era_id)

    @app.post("/eras/{era_id}/delete")
    async def delete_era(era_id: int):
        async with engine.begin() as conn:
            await era_rules.delete(conn, era_id)
        return redirect("/eras", msg="Deleted. No readings were touched: eras are only labels.")

    # ---- comments -------------------------------------------------------------

    @app.get("/comments", response_class=HTMLResponse)
    async def comments_page(request: Request):
        params = request.query_params
        async with engine.connect() as conn:
            sources = await q.comment_sources(conn)
            where = params.get("where") if params.get("where") in sources else ""
            eras = await era_rules.all_eras(conn)
            first = (await conn.execute(text("SELECT MIN(published_at) FROM content_comment"))).scalar()
            key, w, era = posts_window(params, eras, ps.to_local(first, tz).date() if first else None)
            since, until = ps.local_day_start(w.start, tz), ps.local_day_start(w.end + timedelta(days=1), tz)
            rows = await q.comment_rows(conn, since, until, where)
        mood = cm.tone(rows)
        return page(request, "comments.html", nav="comments", period=key, w=w, era=era, eras=eras, where=where,
                    sources=sources, rows=rows, others=len(cm.others(rows)), questions=cm.questions(rows),
                    talked=cm.talked_about(rows), tone=mood, words=cm.common_words(rows), regulars=cm.regulars(rows),
                    WHERE_NAMES={"youtube": "YouTube", **{n: n.capitalize() for n in sources if n != "youtube"}})

    # ---- A/B tests ------------------------------------------------------------

    @app.get("/tests", response_class=HTMLResponse)
    async def tests_page(request: Request):
        """Lessons pooled from the posting app's A/B tests; the tests are made and closed there."""
        async with engine.connect() as conn:
            tests = await q.ab_tests(conn)
        names = {p: p.capitalize() for p in {r.platform for t in tests for r in t.results}}
        names["all"] = "All platforms"
        return page(request, "tests.html", nav="tests", tests=tests, kinds=abtests.by_kind(tests),
                    per_platform=abtests.by_kind_and_platform(tests, names), styles=abtests.by_style(tests),
                    guesses=abtests.guesses(tests), running=[t for t in tests if t.status == "open"],
                    counted=sum(1 for t in tests if t.counted), excluded=sum(1 for t in tests if t.excluded),
                    PLATFORM_NAMES=names, MIN_RESULTS=abtests.MIN_RESULTS, P_CALL=abtests.P_CALL,
                    result_line=abtests.result_line,
                    # None hides the link; "" is the hub's own root, where posting is.
                    posting_app_url=settings.posting_app_url.rstrip("/") if settings.posting_app_url else None)

    # ---- shows ----------------------------------------------------------------

    async def show_page(request: Request, form: dict[str, Any] | None = None, problems: list[str] | None = None,
                        http_status: int = 200):
        key, today, videos, _, yt = await video_rows(request.query_params)
        kind = request.query_params.get("kind") if request.query_params.get("kind") in yti.KINDS else "video"
        async with engine.connect() as conn:
            show_list = await show_rules.all_shows(conn)
            lists = await show_rules.playlists(conn, yt["id"]) if yt else []
            tags = await show_rules.description_tags(conn, yt["id"]) if yt else []
        counts = {sh.name: sum(1 for v in videos if v.get("show") == sh.name) for sh in show_list}
        editing = None
        if form is None and request.query_params.get("edit"):
            editing = next((sh for sh in show_list if str(sh.id) == request.query_params["edit"]), None)
            if editing:
                form = {"id": editing.id, "name": editing.name, "hashtag": editing.hashtag or "",
                        "playlists": [pl.id for pl in lists if pl.show_id == editing.id]}
        return page(request, "shows.html", http_status, nav="shows", period=key, yt=yt, kind=kind, shows=show_list,
                    playlists=lists, tags=tags, counts=counts, result=yti.show_effects(videos, kind, today),
                    form=form or {"playlists": []}, problems=problems or [], KINDS=yti.KINDS, KIND_LONG=yti.KIND_NAMES,
                    METRICS=yti.METRICS, SHORT=yti.SHORT_METRICS, MIN_VIEWS=yti.MIN_VIEWS,
                    MIN_IMPRESSIONS=yti.MIN_IMPRESSIONS, MIN_GROUP=yti.MIN_GROUP, NO_SHOW=yti.NO_SHOW)

    @app.get("/shows", response_class=HTMLResponse)
    async def shows_page(request: Request):
        return await show_page(request)

    async def show_form(request: Request, editing: int | None):
        raw = await request.form()
        form = {"id": editing, "name": str(raw.get("name", "")), "hashtag": str(raw.get("hashtag", "")),
                "playlists": [str(p) for p in raw.getlist("playlist")]}
        hashtag = show_rules.clean_tag(form["hashtag"])
        async with engine.begin() as conn:
            others = await show_rules.all_shows(conn)
            if editing is not None and not any(sh.id == editing for sh in others):
                return redirect("/shows", error="That show no longer exists.")
            if problems := show_rules.problems(form["name"], hashtag, others, editing):
                return await show_page(request, form, problems, 400)
            await show_rules.save(conn, form["name"], hashtag, form["playlists"], now_utc(), editing)
        return redirect("/shows", msg=f"Saved the show “{form['name'].strip()}”.")

    @app.post("/shows")
    async def add_show(request: Request):
        return await show_form(request, None)

    @app.post("/shows/{show_id}")
    async def edit_show(request: Request, show_id: int):
        return await show_form(request, show_id)

    @app.post("/shows/{show_id}/delete")
    async def delete_show(show_id: int):
        async with engine.begin() as conn:
            await show_rules.delete(conn, show_id)
        return redirect("/shows", msg="Deleted. No readings were touched: shows are only labels.")

    # ---- admin ----------------------------------------------------------------

    async def key_status() -> tuple[list[dict[str, Any]], list[str]]:
        saved = await vault.stored(engine)
        _, problems = await vault.effective_settings(engine, settings)
        rows = []
        for m in vault.MANAGED:
            from_env = getattr(settings, m.field).strip()
            s = saved.get(m.name)
            rows.append({"name": m.name, "label": m.label, "group": m.group,
                         "in_use": "admin page" if s else ("metrics.env" if from_env else None),
                         "fingerprint": s.fingerprint if s else (vault.fingerprint(from_env) if from_env else None),
                         "length": s.length if s else (len(from_env) if from_env else None),
                         "updated_at": s.updated_at if s else None, "env_too": bool(from_env) and bool(s)})
        return rows, problems

    @app.get("/admin", response_class=HTMLResponse)
    async def admin(request: Request):
        async with engine.connect() as conn:
            status = await q.pull_status(conn)
            counts = await q.counts(conn)
        keys, problems = await key_status()
        current, _ = await vault.effective_settings(engine, settings)
        nxt = next_run(now_utc(), settings.pull_at, settings.tz)
        return page(request, "admin.html", status=status, counts=counts, keys=keys, problems=problems,
                    can_save=bool(settings.metrics_secret_key.strip()), next_pull=nxt,
                    configured={"posting": bool(current.posting_api_token), "youtube": current.youtube_configured,
                                "curator": bool(current.curator_api_token)})

    async def check_youtube(candidate: Settings) -> str:
        async with YouTubeClient(candidate, transport=youtube_transport) as client:
            return await client.channel_title()

    async def check_posting(candidate: Settings) -> None:
        async with PostingClient(candidate, transport=posting_transport) as client:
            await client.ping()

    async def check_curator(candidate: Settings) -> None:
        async with CuratorClient(candidate, transport=curator_transport) as client:
            await client.ping()

    @app.post("/admin/keys/{group}")
    async def save_keys(request: Request, group: str):
        if group not in ("youtube", "posting", "curator"):
            return redirect("/admin", error="Unknown key group.")
        form = await request.form()
        entered = {m.name: str(form.get(m.name) or "").strip() for m in vault.MANAGED if m.group == group}
        entered = {k: v for k, v in entered.items() if v}
        if not entered:
            return redirect("/admin#keys", error="Nothing was entered, so nothing changed.")
        try:
            entered = {k: vault.check_value(k, v) for k, v in entered.items()}
        except vault.VaultError as exc:
            return redirect("/admin#keys", error=str(exc))
        current, _ = await vault.effective_settings(engine, settings)
        candidate = current.model_copy(update={vault.BY_NAME[k].field: v for k, v in entered.items()})
        checked = ""
        try:
            if group == "youtube":
                checked = f"Google signed in as “{await check_youtube(candidate)}”."
            elif group == "curator":
                await check_curator(candidate)
                checked = "The curator accepted the token."
            else:
                await check_posting(candidate)
                checked = "The posting app accepted the token."
        except (YouTubeError, PostingError, CuratorError, httpx.HTTPError) as exc:
            if not form.get("save_anyway"):
                return redirect("/admin#keys", error=f"Not saved: the check failed ({exc}). Nothing changed. "
                                                     "Tick “Save even if the check fails” only if the other side is down.")
            checked = f"Saved without a working check ({exc})."
        try:
            await vault.save(engine, settings, entered, now_utc())
        except vault.VaultError as exc:
            return redirect("/admin#keys", error=str(exc))
        names = ", ".join(vault.BY_NAME[k].label for k in entered)
        log.info("Admin page saved: %s", ", ".join(entered))
        return redirect("/admin#keys", msg=f"Saved {names}. {checked} The next pull uses it.")

    @app.post("/admin/keys/{group}/forget")
    async def forget_keys(group: str):
        names = [m.name for m in vault.MANAGED if m.group == group]
        if not names:
            return redirect("/admin", error="Unknown key group.")
        await vault.forget(engine, names)
        log.info("Admin page removed the saved %s keys", group)
        return redirect("/admin#keys", msg="Removed the keys saved here; metrics.env's are used again from the next pull.")

    @app.post("/admin/pull")
    async def pull_now(request: Request):
        source = str((await request.form()).get("source") or "")
        if source not in ("posting", "youtube", "curator"):
            return redirect("/admin", error="Unknown source.")
        async with engine.begin() as conn:
            waiting = (await conn.execute(text("SELECT 1 FROM pull_request WHERE source = :s AND taken_at IS NULL"),
                                          {"s": source})).first()
            if not waiting:
                await conn.execute(text("INSERT INTO pull_request (source, requested_at) VALUES (:s, :t)"),
                                   {"s": source, "t": now_utc()})
        return redirect("/admin#pulls", msg=f"Asked for a {source} pull. The puller starts it within a minute; "
                                            "reload this page to follow it.")

    @app.exception_handler(404)
    async def not_found(request: Request, exc) -> Response:
        return page(request, "missing.html", 404, what="There is no page here.")

    app.add_middleware(mount.RootPathMiddleware)  # added last, so outermost: before the guards
    return app
