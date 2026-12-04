"""The curator's web page: rank, rate, draft and approve posts, manage sources.

Without a password it answers on localhost only. Being on localhost is not
the same as being private, though -- any web page open in the same browser
can submit a form to http://127.0.0.1:8001, and a DNS-rebinding page can even
read the answers. ``_local_only`` refuses both: requests must name a local
Host (or, with a login, one in ``CURATOR_ALLOWED_HOSTS``), and a POST that
says where it came from must have come from here.

With ``CURATOR_PASSWORD_HASH`` set, ``_login_required`` asks for the password
before every page and every POST: on the home server the page is reachable
from the whole network, AI agents on the PC included.
"""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from curator import (
    ab,
    auth,
    database,
    drafting,
    email_feed,
    export,
    foryou,
    fulltext,
    links,
    media,
    posting,
    scoring,
    stories,
    subreddits,
    threads,
    tones,
)
from curator import articles as article_service
from curator import bubble as bubble_view
from curator import private as private_mod
from curator import sources as source_admin
from curator import trends as trend_service
from curator import window as score_window
from curator.collection import (
    CROSS_STATUS_KEY,
    NEWSAPI_USAGE_KEY,
    TRENDS_STATUS_KEY,
    get_state,
    search_web,
    set_state,
)
from curator.collectors import trend_feeds
from curator.collectors.base import CollectedArticle, CollectorError
from curator.config import get_settings
from curator.droplet import (
    DropletClient,
    DropletError,
    DropletRejected,
    compose_url,
    droplet_origin,
)
from curator.ingest import normalise_url, store_articles, url_hash
from curator.jobs import ALL_STAGES, CuratorScheduler
from curator.models import (
    POST_KINDS,
    REASON_GROUPS,
    Article,
    OutletRating,
    PublishedPost,
    Source,
    Topic,
    TrendSubreddit,
    post_kind,
    post_link,
)
from curator.ratings import queries as rating_queries
from curator.ratings.link import (
    LEAN_LABELS,
    RELIABILITY_LABELS,
    RatingRejected,
    bridge,
    set_manual_rating,
    unbridge,
)
from curator.ratings.normalise import BAND_SCORE_RANGES, band_for_score
from curator.scoring import OllamaClient
from curator.timeutils import (
    QUICK_PICKS,
    format_local,
    format_local_input,
    parse_local_input,
    quick_pick,
    utcnow,
)

logger = logging.getLogger(__name__)

#: Where an article kept from a search is credited when its outlet is unknown.
WEB_SEARCH_SOURCE = "Web search"

HERE = Path(__file__).resolve().parent
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
#: The run buttons. Scoring has no button of its own: Catch up
#: (``/run/catch-up``) runs it, once a day, and "Score now" does one article.
RUN_STAGES = {
    "collect": ("collect",),
    "trends": ("trends",),
    "draft": ("draft",),
    "sync": ("sync",),
    "foryou": ("foryou",),
    "all": ALL_STAGES,
}
#: The Articles page's "For you" mode.
FOR_YOU_URL = "/?feed=for-you"
POST_TABS = {
    "drafts": ("draft", "sending", "approved"),
    "scheduled": ("scheduled",),
    "sent": ("queued", "posted", "partial", "failed", "cancelled", "skipped"),
    "rejected": ("rejected",),
}


def make_droplet() -> DropletClient:
    """The droplet client the pages use. A function so tests can swap it."""
    return DropletClient(get_settings())

def make_web_client() -> httpx.AsyncClient:
    """The client for searching the web. A function so tests can swap it."""
    return httpx.AsyncClient(follow_redirects=True)


templates = Jinja2Templates(directory=str(HERE / "templates"))
STATIC_DIR = HERE / "static"


def static_url(path: str) -> str:
    """A static file's address, versioned by its modification time.

    A browser keeps its cached copy of an unchanging address, so after a pull the
    page went on using the old stylesheet; a new version is a new address.
    """
    try:
        version = int((STATIC_DIR / path).stat().st_mtime)
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={version}"


templates.env.globals["static_url"] = static_url
templates.env.globals["REASON_GROUPS"] = REASON_GROUPS
templates.env.globals["TONE_GROUPS"] = tones.GROUPS
templates.env.globals["DEFAULT_TONE"] = tones.DEFAULT_TONE
templates.env.globals["tone_label"] = tones.label
templates.env.filters["local"] = format_local
templates.env.globals["unscored_reason"] = scoring.unscored_reason
templates.env.globals["latest_reading"] = posting.latest_reading
templates.env.globals["droplet_origin"] = lambda: droplet_origin(get_settings())
templates.env.globals["compose_url"] = lambda tool, **kw: compose_url(get_settings(), tool, **kw)
templates.env.globals["login_enabled"] = lambda: get_settings().login_enabled
# The other two apps, linked from the header. Only the posting app's *public* address is a link
# a browser can open (DROPLET_URL may be Docker-internal); blank hides a link.
templates.env.globals["email_enabled"] = lambda: bool(get_settings().email_feed_url.strip())
templates.env.globals["email_has_real_link"] = email_feed.has_real_link
templates.env.globals["other_apps"] = lambda: [
    (name, url) for name, url in (("Posting", get_settings().droplet_public_url), ("Metrics", get_settings().metrics_url)) if url
]


def _score_class(score: float | None) -> str:
    if score is None:
        return "score-none"
    if score >= 65:
        return "score-high"
    if score >= 40:
        return "score-mid"
    return "score-low"


templates.env.filters["score_class"] = _score_class


def _band_of(rating: OutletRating | None) -> str | None:
    """The factual band a rating is shown (and filtered) under."""
    return band_for_score(rating.reliability_score) if rating is not None else None


templates.env.filters["band"] = _band_of
templates.env.filters["band_class"] = lambda band: (band or "none").replace(" ", "-")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    problems = settings.serve_problems()
    if problems:
        raise RuntimeError(" ".join(problems))
    await database.init_db()
    scheduler = CuratorScheduler(settings)
    app.state.scheduler = scheduler
    app.state.send_tasks = set()
    if settings.run_jobs_in_server:
        scheduler.start()
    yield
    scheduler.shutdown()
    await posting.wait_for(app.state.send_tasks)
    await database.dispose()


app = FastAPI(title="News Curator", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(export.router)


def _host_of(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return urlsplit(value if "//" in value else f"//{value}").hostname
    except ValueError:
        return None


#: Reached without logging in: the login itself, the stylesheet it uses, and
#: Docker's health check, which learns nothing but "up".
OPEN_PATHS = {"/login", "/healthz"}
login_throttle = auth.LoginThrottle()


def _logged_in(request: Request) -> bool:
    settings = get_settings()
    return auth.session_valid(
        request.cookies.get(auth.COOKIE_NAME), settings.curator_session_secret.strip(),
        settings.curator_password_hash, time.time(),
    )


# Registered before ``_local_only`` so that it runs after it: a request for a
# wrong Host is refused before it is asked to log in.
@app.middleware("http")
async def _login_required(request: Request, call_next):
    path = request.url.path
    # The export carries its own token (the metrics app runs unattended); its route checks it.
    if (not get_settings().login_enabled or path in OPEN_PATHS
            or path.startswith((export.PREFIX, "/static/")) or _logged_in(request)):
        return await call_next(request)
    if request.method in ("GET", "HEAD") and not path.startswith("/api/"):
        here = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(f"/login?{urlencode({'next': here})}", status_code=303)
    # A form or a script's call is never redirected: a POST would be lost on
    # the way, and a script wants a status, not a login page.
    return PlainTextResponse("Log in first.", status_code=401)


@app.middleware("http")
async def _local_only(request: Request, call_next):
    settings = get_settings()
    claimed_host = (request.headers.get("host") or "").strip().lower()
    host = _host_of(claimed_host)
    # The metrics app calls the export by its Docker name (curator:8001). The Host check is a guard
    # against browsers (DNS rebinding); a request that carries the export's token is not a browser
    # page reading answers it should not, so it need not be listed in CURATOR_ALLOWED_HOSTS.
    if request.method == "GET" and request.url.path.startswith(export.PREFIX) and export.token_ok(request):
        return await call_next(request)
    # Other hosts only with a login: they are how the page is reached from
    # other machines. Matched whole, port included, as the browser sends it.
    allowed = host in LOCAL_HOSTS or (settings.login_enabled and claimed_host in settings.allowed_hosts)
    if not allowed:
        return PlainTextResponse("This page only answers on localhost or CURATOR_ALLOWED_HOSTS.",
                                 status_code=403)
    if request.method == "POST":
        # Browsers send Origin on every cross-site POST; Referer as a fallback.
        # Compared host *and port*: another dev server on localhost:3000 is a
        # different site too. "null" is what a sandboxed or file:// page sends.
        claimed = request.headers.get("origin") or request.headers.get("referer")
        if claimed is not None:
            try:
                same = urlsplit(claimed).netloc == request.headers.get("host")
            except ValueError:
                same = False
            if not same:
                return PlainTextResponse("Cross-site request refused.", status_code=403)
    return await call_next(request)


# --- Helpers -----------------------------------------------------------------


def _when(raw: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


#: Whether Ollama answered, and when that was asked (monotonic seconds).
_ollama_seen: dict = {}
OLLAMA_CHECK_SECONDS = 60


async def ollama_probe(timeout: float = 2.0) -> bool:
    """Ask Ollama whether it is up. A function so tests can swap it."""
    async with make_web_client() as client:
        return await scoring.ollama_answers(client, get_settings(), timeout=timeout)


async def ollama_ready() -> str | None:
    """Why a draft cannot be written now, or None when Ollama answers.

    Asked afresh (and remembered for the Articles page), never from the
    minute-old answer: the PC may have just been switched on. Without it a
    Draft click with the PC off spent up to a minute on the droplet and
    Google before Ollama was asked at all, then waited on the connection.
    """
    # Longer than the Articles page's two seconds: refusing a draft the PC
    # could have written is worse than a page that loads a moment later.
    ok = await ollama_probe(timeout=5.0)
    _ollama_seen.update(ok=ok, at=time.monotonic())
    if ok:
        return None
    return (f"Ollama at {get_settings().ollama_url} is not answering, so nothing was drafted. "
            "Is the PC on, with Ollama running?")


async def ollama_up() -> bool:
    """Whether Ollama answers, remembered for a minute so the Articles page
    does not wait on the PC at every load."""
    at = _ollama_seen.get("at")
    if at is None or time.monotonic() - at > OLLAMA_CHECK_SECONDS:
        _ollama_seen.update(ok=await ollama_probe(), at=time.monotonic())
    return _ollama_seen["ok"]


def _safe_next(raw: str | None, default: str = "/") -> str:
    """A same-site path to go back to. Anything else becomes the default."""
    if not raw or not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return default
    return raw


def _redirect(target: str, *, msg: str | None = None, error: str | None = None,
              anchor: str | None = None) -> RedirectResponse:
    """Redirect with a message, encoded -- it is built from user input."""
    parts = urlsplit(target)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("msg", "error")]
    if msg:
        query.append(("msg", msg))
    if error:
        query.append(("error", error))
    url = urlunsplit(("", "", parts.path, urlencode(query), anchor or ""))
    return RedirectResponse(url, status_code=303)


def _int_or_none(raw) -> int | None:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _float_or_none(raw) -> float | None:
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _credibility(raw) -> float | None:
    value = _float_or_none(raw)
    if value is None or not 0.0 <= value <= 1.0:
        return None
    return value


def _keywords(raw: str | None) -> list[str]:
    return [k.strip() for k in (raw or "").split(",") if k.strip()][:50]


# --- Articles ----------------------------------------------------------------


async def _email_status(db: AsyncSession) -> dict:
    """The last email pull, with its time as a datetime for the page."""
    status = await get_state(db, email_feed.STATE_KEY)
    try:
        status["at"] = datetime.fromisoformat(status["at"]) if status.get("at") else None
    except (TypeError, ValueError):
        status["at"] = None
    return status


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, db: AsyncSession = Depends(database.get_db)):
    q = request.query_params
    days = _int_or_none(q.get("days"))
    email_view = q.get("feed") == "email"
    for_you_view = (
        (q.get("view") if q.get("view") in article_service.FOR_YOU_VIEWS else "recent")
        if q.get("feed") == "for-you" else None
    )
    filters = article_service.ArticleFilters(
        topic_id=_int_or_none(q.get("topic")),
        min_score=_float_or_none(q.get("min_score")),
        rated=q.get("rated") if q.get("rated") in ("yes", "no", "noreasons") else None,
        scored=q.get("scored") if q.get("scored") in ("yes", "no") else None,
        # Looking for something is not limited to the last week unless asked.
        # Nor is the clean-up list, or For you's older views: what they list is
        # mostly older than a week.
        days=(0 if (q.get("q") or "").strip() or q.get("copies") or q.get("rated") == "noreasons"
              or (for_you_view or "recent") != "recent" or email_view
              else 7) if days is None else max(days, 0),
        show_duplicates=q.get("dupes") == "1",
        mbfc=q.get("mbfc") if q.get("mbfc") in (*BAND_SCORE_RANGES, "unrated") else None,
        q=(q.get("q") or "").strip()[:200] or None,
        agency=(q.get("agency") or "").strip()[:255] or None,
        copies_of=_int_or_none(q.get("copies")),
        for_you=for_you_view,
        email=email_view,
        bubble=q.get("feed") == "bubble",
        for_you_email=for_you_view is not None and q.get("only") == "email",
        page=max(_int_or_none(q.get("page")) or 1, 1),
    )
    wide = await trend_service.clusters(db)
    bubble_page = None
    if filters.bubble:
        bubble_page = await bubble_view.bubble(
            db, wide_boards=get_settings().wide_trend_boards, page=filters.page,
            page_size=article_service.PAGE_SIZE,
        )
        rows, total = bubble_page.articles, bubble_page.total
    else:
        rows, total = await article_service.list_articles(db, filters)
    for_you_status = await foryou.status(db) if filters.for_you else None
    topics = (await db.scalars(select(Topic).order_by(Topic.name))).all()
    scheduler: CuratorScheduler = request.app.state.scheduler
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    settings = get_settings()
    now = utcnow()
    last_done = await get_state(db, score_window.LAST_DONE_KEY)
    last_run = await get_state(db, score_window.LAST_RUN_KEY)

    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "articles": rows,
            "total": total,
            "filters": filters,
            "page_size": article_service.PAGE_SIZE,
            "topics": topics,
            "bands": list(BAND_SCORE_RANGES),
            "agencies": await article_service.agencies(db),
            "trend_boards": await trend_service.boards(db, lens="news", per_board=5),
            "wide": wide[:5],
            "wide_for": bubble_page.trending if bubble_page else trend_service.match_articles(rows, wide),
            "bubble": bubble_page,
            "wide_boards": get_settings().wide_trend_boards,
            "also_by": await stories.also_reported_by(db, [a.id for a in rows]),
            "with_posts": set((await db.scalars(
                select(PublishedPost.article_id).where(PublishedPost.article_id.in_([a.id for a in rows]))
            )).all()),
            "email_status": await _email_status(db) if email_view else {},
            "email_pull_times": [t.strftime("%H:%M") for t in settings.email_pull_at or []],
            "for_you_status": for_you_status,
            "for_you_at": datetime.fromisoformat(for_you_status["at"])
            if for_you_status and for_you_status.get("at") else None,
            "because": await foryou.because_titles(db, rows) if filters.for_you else {},
            "trends_status": await get_state(db, TRENDS_STATUS_KEY),
            "stats": await article_service.counts(db),
            "queue": await scoring.scoring_status(db),
            "scheduler": scheduler,
            "scoring_info": {
                "window": score_window.describe(settings),
                "in_window": score_window.in_window(settings, now),
                "ollama": await ollama_up(),
                "last_done": _when(last_done.get("finished")),
                "scored": last_done.get("scored"),
                # A later run Ollama stopped: the PC went off, say.
                "last_failed": _when(last_run.get("finished"))
                if last_run.get("complete") is False and last_run.get("stopped") else None,
                "last_failed_why": last_run.get("stopped"),
                "next": scheduler.next_scoring(now),
                "ran_today": score_window.ran_today(last_done, settings, now),
            },
            "here": _safe_next(here),
            "query_without_page": urlencode(
                [(k, v) for k, v in q.multi_items() if k not in ("page", "msg", "error")]
            ),
            "msg": q.get("msg"),
            "error": q.get("error"),
        },
    )


@app.post("/articles/{article_id}/rate")
async def rate(article_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    back = _safe_next(form.get("next"))
    try:
        await article_service.rate_article(
            db, article_id, form.get("interest"), form.get("factuality"), form.get("feedback"),
            reasons=form.getlist("reasons"),
        )
    except article_service.RatingRejected as exc:
        return _redirect(back, error=str(exc), anchor=f"a{article_id}")
    return _redirect(back, msg="Rating saved.", anchor=f"a{article_id}")


@app.post("/articles/{article_id}/keep")
async def keep_from_prune(article_id: int, request: Request,
                          db: AsyncSession = Depends(database.get_db)):
    """The Prevent prune tick. The page asks before unticking (articles.js)."""
    form = await request.form()
    back = _safe_next(form.get("next"))
    keep = "1" in form.getlist("keep")
    done = await db.execute(
        update(Article).where(Article.id == article_id).values(keep_from_prune=keep)
    )
    if not done.rowcount:
        return _redirect(back, error="That article no longer exists.")
    await db.commit()
    return _redirect(
        back, anchor=f"a{article_id}",
        msg="Kept from pruning until you untick it or give it a post." if keep
        else "It can be pruned again.",
    )


@app.post("/articles/{article_id}/reasons")
async def update_reasons(article_id: int, request: Request,
                         db: AsyncSession = Depends(database.get_db)):
    """Clean-up: change the newest rating's reasons, keeping its score and date."""
    form = await request.form()
    back = _safe_next(form.get("next"))
    try:
        await article_service.set_reasons(
            db, article_id, form.getlist("reasons"), interest=form.get("interest"),
            factuality=form.get("factuality"), feedback=form.get("feedback"),
        )
    except article_service.RatingRejected as exc:
        return _redirect(back, error=str(exc), anchor=f"a{article_id}")
    return _redirect(back, msg="Reasons updated.", anchor=f"a{article_id}")


@app.post("/articles/{article_id}/score")
async def score_now(article_id: int, request: Request,
                    db: AsyncSession = Depends(database.get_db)):
    """Score one article by hand, whatever state it is in."""
    back = _safe_next((await request.form()).get("next"))
    article = await db.get(Article, article_id)
    if article is None:
        return _redirect(back, error="That article no longer exists.")
    async with make_web_client() as client:
        try:
            kind, value = await scoring.score_article(
                db, OllamaClient(client, get_settings()), article
            )
        except scoring.OllamaUnavailable as exc:
            return _redirect(back, error=str(exc), anchor=f"a{article_id}")
    if kind == "scored":
        return _redirect(back, msg=f"Scored {float(value):.0f}.", anchor=f"a{article_id}")
    if kind == "unrated":
        return _redirect(back, error=scoring.unscored_reason(article).text, anchor=f"a{article_id}")
    return _redirect(back, error=f"Not scored ({kind}): {str(value)[:200]}", anchor=f"a{article_id}")


# --- Login --------------------------------------------------------------------


@app.get("/healthz")
async def healthz():
    return PlainTextResponse("ok")


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    q = request.query_params
    back = _safe_next(q.get("next"))
    if not get_settings().login_enabled or _logged_in(request):
        return RedirectResponse(back, status_code=303)
    return templates.TemplateResponse(
        request, "login.html", {"next": back, "msg": q.get("msg"), "error": q.get("error")}
    )


@app.post("/login")
async def login(request: Request):
    settings = get_settings()
    form = await request.form()
    back = _safe_next(form.get("next"))
    if not settings.login_enabled:
        return _redirect(back)
    address = request.client.host if request.client else "unknown"
    wait = login_throttle.wait_seconds(address)
    if wait:
        minutes = max(1, round(wait / 60))
        return _redirect(f"/login?{urlencode({'next': back})}",
                         error=f"Too many wrong passwords. Try again in {minutes} minute{'s' if minutes != 1 else ''}.")
    password = str(form.get("password") or "")
    # scrypt takes a while on purpose; off the event loop so the page and the
    # schedule carry on meanwhile.
    if not await asyncio.to_thread(auth.verify_password, password, settings.curator_password_hash):
        login_throttle.failed(address)
        logger.warning("Wrong password for the curator page from %s", address)
        return _redirect(f"/login?{urlencode({'next': back})}", error="Wrong password.")
    login_throttle.succeeded(address)
    response = _redirect(back)
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.make_session(settings.curator_session_secret.strip(), settings.curator_password_hash, time.time()),
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        # Only over https: on plain http a Secure cookie is never sent back.
        secure=request.url.scheme == "https",
        path="/",
    )
    return response


@app.post("/logout")
async def logout(request: Request):
    response = _redirect("/login" if get_settings().login_enabled else "/", msg="Logged out.")
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return response


# --- Running the cycle -----------------------------------------------------------


@app.post("/run/catch-up")
async def catch_up(request: Request):
    """Score now, unless a scoring run already finished today (local time).

    For a day the PC was off through the scoring window. Once a day so a click
    on a busy morning does not start a second pass over what was just scored.
    """
    settings = get_settings()
    scheduler: CuratorScheduler = request.app.state.scheduler
    if scheduler.busy:
        return _redirect("/", error="A run is already in progress.")
    async with database.sessionmaker()() as db:
        done = await get_state(db, score_window.LAST_DONE_KEY)
    now = utcnow()
    if score_window.ran_today(done, settings, now):
        upcoming = scheduler.next_scoring(now)
        return _redirect("/", msg=(
            f"Scoring already ran today: finished {format_local(datetime.fromisoformat(done['finished']))}, "
            f"{done.get('scored', 0)} scored."
            + (f" Next scoring {format_local(upcoming)}." if upcoming else "")
            + " Use Score now on an article to score it anyway."
        ))
    task = asyncio.create_task(scheduler.cycle(("score", "foryou")))
    request.app.state.run_task = task
    return _redirect("/", msg="Catching up: scoring, then For you. Refresh in a minute.")


@app.post("/run/{stage}")
async def run_now(stage: str, request: Request):
    stages = RUN_STAGES.get(stage)
    if stages is None:
        return _redirect("/", error=f"Unknown step {stage!r}.")
    back = FOR_YOU_URL if stage == "foryou" else "/"
    scheduler: CuratorScheduler = request.app.state.scheduler
    if scheduler.busy:
        return _redirect(back, error="A run is already in progress.")
    # Not awaited: scoring a batch takes minutes, and the page should come
    # back now. The task is kept on the app so it is not garbage-collected.
    # "Run everything now" keeps to the scoring window, as the schedule does.
    task = asyncio.create_task(scheduler.cycle(stages, window=stage == "all"))
    request.app.state.run_task = task
    return _redirect(back, msg=f"Started: {' → '.join(stages)}. Refresh in a minute.")


# --- Trends ------------------------------------------------------------------


def _trend_errors(status: dict) -> dict:
    return status.get("feeds") or {}


TREND_LENSES = ("news", "local", "all", "across")


@app.get("/trends", response_class=HTMLResponse)
async def trends_page(request: Request, db: AsyncSession = Depends(database.get_db)):
    q = request.query_params
    lens = q.get("lens") if q.get("lens") in TREND_LENSES else "news"
    status = await get_state(db, TRENDS_STATUS_KEY)
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "trends.html",
        {
            "lens": lens,
            "boards": [] if lens == "across" else await trend_service.boards(
                db, lens=lens, per_board=25, errors=_trend_errors(status)
            ),
            "clusters": await trend_service.clusters(db) if lens == "across" else [],
            "cross_status": await get_state(db, CROSS_STATUS_KEY),
            "subreddits": await subreddits.listing(db, settings),
            "categories": subreddits.CATEGORIES,
            "trends_status": status,
            "msg": q.get("msg"),
            "error": q.get("error"),
        },
    )


@app.post("/trends/subreddits/add")
async def add_subreddit(request: Request, db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    back = "/trends?lens=" + (form.get("lens") if form.get("lens") in TREND_LENSES else "news")
    try:
        row = await subreddits.add(db, form.get("name"), form.get("category") or "news")
    except subreddits.SubredditRejected as exc:
        return _redirect(back, error=str(exc))
    # Try it now, so a typo or a block shows here and not after the next run.
    settings = get_settings()
    async with make_web_client() as client:
        try:
            found = await trend_feeds.fetch_subreddit(client, row.name, settings)
            note = f"Added r/{row.name}: {len(found)} posts found."
        except CollectorError as exc:
            return _redirect(back, error=f"Added r/{row.name}, but fetching it failed: {exc}")
    return _redirect(back, msg=note + " Press Fetch now to fill its board.")


@app.post("/trends/subreddits/{sub_id}/update")
async def update_subreddit(sub_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    row = await db.get(TrendSubreddit, sub_id)
    if row is None:
        return _redirect("/trends", error="That subreddit is no longer listed.")
    form = await request.form()
    if form.get("category") in subreddits.CATEGORIES:
        row.category = form.get("category")
    row.is_active = form.get("is_active") == "on"
    await db.commit()
    return _redirect("/trends", msg=f"Saved r/{row.name}. Its board updates on the next fetch.")


@app.post("/trends/subreddits/{sub_id}/delete")
async def delete_subreddit(sub_id: int, db: AsyncSession = Depends(database.get_db)):
    row = await db.get(TrendSubreddit, sub_id)
    if row is not None:
        name = row.name
        await db.delete(row)
        await db.commit()
        return _redirect("/trends", msg=f"Removed r/{name}.")
    return _redirect("/trends", error="That subreddit is no longer listed.")


# --- Searching the web -------------------------------------------------------

SEARCH_DAYS = {1: "Past day", 7: "Past week", 30: "Past month"}
MAX_SAVE = 100


@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, db: AsyncSession = Depends(database.get_db)):
    q = request.query_params
    query = (q.get("q") or "").strip()[:300]
    days = _int_or_none(q.get("days"))
    days = days if days in SEARCH_DAYS else 1
    results: list[CollectedArticle] = []
    stored: set[int] = set()
    note = problem = None
    if query:
        settings = get_settings()
        now = utcnow()
        async with make_web_client() as client:
            try:
                results, note = await search_web(
                    db, client, settings, query, since=now - timedelta(days=days),
                    now=now, days=days,
                )
            except CollectorError as exc:
                problem = str(exc)
        # Each result's address becomes an href on this page before ingest ever
        # sees it, and a "javascript:" one from a search service would run here,
        # logged in. Shown only what ingest would keep.
        results = [item for item in results if normalise_url(item.url)]
        for index, item in enumerate(results):
            url = normalise_url(item.url)
            if url and await db.scalar(select(Article.id).where(Article.url_hash == url_hash(url))):
                stored.add(index)
    return templates.TemplateResponse(
        request,
        "search.html",
        {
            "query": query,
            "days": days,
            "windows": SEARCH_DAYS,
            "results": results,
            "stored": stored,
            "note": note,
            "problem": problem,
            "msg": q.get("msg"),
            "error": q.get("error"),
        },
    )


@app.post("/search/save")
async def save_search_results(request: Request, db: AsyncSession = Depends(database.get_db)):
    """Keep the ticked results as articles, so they are scored and draftable."""
    form = await request.form()
    query, days = (form.get("q") or "")[:300], form.get("days") or "1"
    back = "/search?" + urlencode({"q": query, "days": days})
    titles, urls = form.getlist("title"), form.getlist("url")
    publishers, published = form.getlist("publisher"), form.getlist("published")
    if not (len(titles) == len(urls) == len(publishers) == len(published)) or len(urls) > MAX_SAVE:
        return _redirect(back, error="Those results could not be read; search again.")
    picked = {i for i in (_int_or_none(v) for v in form.getlist("pick")) if i is not None}
    items = []
    for index in sorted(picked):
        if not 0 <= index < len(urls):
            continue
        try:
            when = datetime.fromisoformat(published[index]) if published[index] else None
        except ValueError:
            when = None
        items.append(CollectedArticle(
            title=titles[index], url=urls[index], published_at=when,
            publisher=publishers[index] or None,
        ))
    if not items:
        return _redirect(back, error="Tick the articles to keep.")
    source = await db.scalar(select(Source).where(Source.name == WEB_SEARCH_SOURCE))
    if source is None:
        source = Source(name=WEB_SEARCH_SOURCE, source_type="publisher", config={},
                        credibility=0.5, is_active=True)
        db.add(source)
        await db.flush()
    result = await store_articles(db, source, items)
    await db.commit()
    return _redirect(
        back,
        msg=f"Kept {result.stored} new articles"
        + (f" ({result.duplicates} duplicates of stories already stored)" if result.duplicates else "")
        + (f", skipped {result.skipped} already stored" if result.skipped else "")
        + ". Articles from an outlet with no rating are stored but not scored.",
    )


# --- Sources and topics ------------------------------------------------------


@app.get("/sources", response_class=HTMLResponse)
async def sources_page(request: Request, db: AsyncSession = Depends(database.get_db)):
    sources = (
        await db.scalars(select(Source).order_by(Source.source_type, Source.name))
    ).all()
    counts = dict(
        (await db.execute(select(Article.source_id, func.count()).group_by(Article.source_id))).all()
    )
    topics = (await db.scalars(select(Topic).order_by(Topic.name))).all()
    settings = get_settings()
    usage = await get_state(db, NEWSAPI_USAGE_KEY)
    return templates.TemplateResponse(
        request,
        "sources.html",
        {
            "sources": sources,
            "article_counts": counts,
            "topics": topics,
            "newsapi_configured": bool(settings.newsapi_key),
            "newsapi_used": usage.get("count", 0)
            if usage.get("date") == utcnow().date().isoformat()
            else 0,
            "newsapi_budget": settings.newsapi_daily_budget,
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
        },
    )


@app.post("/sources/add")
async def add_source(request: Request, db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    name = (form.get("name") or "").strip()[:255]
    source_type = form.get("source_type")
    target = (form.get("target") or "").strip()
    credibility = _credibility(form.get("credibility") or "0.5")

    if not name:
        return _redirect("/sources", error="Give the source a name.")
    if source_type not in ("rss", "search", "newsapi"):
        return _redirect("/sources", error="Choose an RSS feed or a search.")
    if credibility is None:
        return _redirect("/sources", error="Credibility is a number from 0 to 1.")
    if await db.scalar(select(Source.id).where(Source.name == name)):
        return _redirect("/sources", error=f"There is already a source called {name!r}.")

    if source_type == "rss":
        url = normalise_url(target)
        if url is None:
            return _redirect("/sources", error="The feed URL must start with http:// or https://.")
        config = {"url": target}
    else:
        if not target:
            return _redirect("/sources", error="A search needs something to search for.")
        config = {"query": target[:500]}

    db.add(Source(name=name, source_type=source_type, config=config,
                  credibility=credibility, is_active=True))
    await source_admin.forget_deleted(db, name)
    await db.commit()
    return _redirect("/sources", msg=f"Added {name}.")


@app.post("/sources/{source_id}/update")
async def update_source(source_id: int, request: Request,
                        db: AsyncSession = Depends(database.get_db)):
    source = await db.get(Source, source_id)
    if source is None:
        return _redirect("/sources", error="That source no longer exists.")
    form = await request.form()

    credibility = _credibility(form.get("credibility"))
    if credibility is None:
        return _redirect("/sources", error="Credibility is a number from 0 to 1.")
    source.credibility = credibility
    source.is_active = form.get("is_active") == "on"
    source.attribution = (form.get("attribution") or "").strip()[:255] or None

    target = (form.get("target") or "").strip()
    if source.source_type == "rss" and target:
        if normalise_url(target) is None:
            return _redirect("/sources", error="The feed URL must start with http:// or https://.")
        source.config = {"url": target}
    elif source.source_type in ("search", "newsapi") and target:
        source.config = {"query": target[:500]}

    await db.commit()
    return _redirect("/sources", msg=f"Saved {source.name}.")


@app.post("/sources/{source_id}/delete")
async def delete_source(source_id: int, request: Request,
                        db: AsyncSession = Depends(database.get_db)):
    source = await db.get(Source, source_id)
    if source is None:
        return _redirect("/sources", error="That source no longer exists.")
    form = await request.form()
    taken = await source_admin.usage(db, source_id)
    if taken.articles and form.get("confirm") != "on":
        # Its articles, scores and ratings go with it, so it has to be asked
        # for: turning the source off keeps the history.
        return _redirect(
            "/sources",
            error=f"{source.name} has {taken.articles} articles; tick the box to delete them too, "
            "or turn the source off instead.",
        )
    name, is_publisher = source.name, source.source_type == "publisher"
    await source_admin.delete_source(db, source)
    detail = f" and its {taken.articles} articles" if taken.articles else ""
    later = (" Articles credited to it will not be stored again; add a source by that name to undo."
             if is_publisher else "")
    return _redirect("/sources", msg=f"Deleted {name}{detail}.{later}")


# --- Ratings -----------------------------------------------------------------


@app.get("/ratings", response_class=HTMLResponse)
async def ratings_page(request: Request, db: AsyncSession = Depends(database.get_db)):
    q = request.query_params
    text = (q.get("q") or "").strip()
    unrated, unrated_total = await rating_queries.unrated_sources(db, text=text)
    finder_for = _int_or_none(q.get("for"))
    finder_source = await db.get(Source, finder_for) if finder_for else None
    find = (q.get("find") or "").strip()
    results = (
        await rating_queries.search_outlets(db, find) if finder_source is not None and find else []
    )
    here = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return templates.TemplateResponse(
        request,
        "ratings.html",
        {
            "unrated": unrated,
            "unrated_total": unrated_total,
            "rated_total": await rating_queries.rated_count(db),
            "bridges": await rating_queries.bridged_sources(db),
            "text": text,
            "finder_source": finder_source,
            "find": find,
            "results": results,
            "reliability_labels": RELIABILITY_LABELS,
            "lean_labels": LEAN_LABELS,
            "here": _safe_next(here, "/ratings"),
            "msg": q.get("msg"),
            "error": q.get("error"),
        },
    )


@app.post("/ratings/{source_id}/link")
async def link_rating(source_id: int, request: Request,
                      db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    back = _safe_next(form.get("next"), "/ratings")
    source = await db.get(Source, source_id)
    rating = await db.get(OutletRating, _int_or_none(form.get("rating_id")) or 0)
    if source is None or rating is None:
        return _redirect(back, error="That source or rating no longer exists.")
    try:
        await bridge(db, source, rating)
    except RatingRejected as exc:
        return _redirect(back, error=str(exc))
    await db.commit()
    return _redirect(
        "/ratings", msg=f"{source.name} is now {rating.outlet_name}; its articles will be scored."
    )


@app.post("/ratings/{source_id}/manual")
async def rate_by_hand(source_id: int, request: Request,
                       db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    back = _safe_next(form.get("next"), "/ratings")
    source = await db.get(Source, source_id)
    if source is None:
        return _redirect(back, error="That source no longer exists.")
    try:
        rating = await set_manual_rating(
            db,
            source,
            reliability=form.get("reliability"),
            number=form.get("number"),
            lean=form.get("lean"),
            now=utcnow(),
        )
    except RatingRejected as exc:
        await db.rollback()
        return _redirect(back, error=str(exc))
    await db.commit()
    return _redirect(
        "/ratings", msg=f"Rated {source.name}: factual reporting {rating.reliability}."
    )


@app.post("/ratings/{source_id}/unlink")
async def unlink_rating(source_id: int, request: Request,
                        db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    back = _safe_next(form.get("next"), "/ratings")
    source = await db.get(Source, source_id)
    if source is None:
        return _redirect(back, error="That source no longer exists.")
    await unbridge(db, source)
    await db.commit()
    return _redirect("/ratings", msg=f"Unlinked {source.name}; the automatic rules decide again.")


@app.post("/topics/add")
async def add_topic(request: Request, db: AsyncSession = Depends(database.get_db)):
    form = await request.form()
    name = (form.get("name") or "").strip()[:255]
    if not name:
        return _redirect("/sources", error="Give the topic a name.")
    if await db.scalar(select(Topic.id).where(Topic.name == name)):
        return _redirect("/sources", error=f"There is already a topic called {name!r}.")
    db.add(
        Topic(
            name=name,
            category=(form.get("category") or "").strip()[:100] or None,
            description=(form.get("description") or "").strip()[:2000] or None,
            keywords=_keywords(form.get("keywords")),
            weight=_float_or_none(form.get("weight")) or 1.0,
            hashtags=posting.parse_hashtags(form.get("hashtags") or "") or None,
            threads_topic=(form.get("threads_topic") or "").strip()[:100] or None,
            is_active=True,
        )
    )
    await db.commit()
    return _redirect("/sources", msg=f"Added topic {name}.")


@app.post("/topics/{topic_id}/update")
async def update_topic(topic_id: int, request: Request,
                       db: AsyncSession = Depends(database.get_db)):
    topic = await db.get(Topic, topic_id)
    if topic is None:
        return _redirect("/sources", error="That topic no longer exists.")
    form = await request.form()
    topic.category = (form.get("category") or "").strip()[:100] or None
    topic.description = (form.get("description") or "").strip()[:2000] or None
    topic.keywords = _keywords(form.get("keywords"))
    topic.hashtags = posting.parse_hashtags(form.get("hashtags") or "") or None
    topic.threads_topic = (form.get("threads_topic") or "").strip()[:100] or None
    topic.is_active = form.get("is_active") == "on"
    await db.commit()
    return _redirect("/sources", msg=f"Saved topic {topic.name}.")


@app.post("/topics/{topic_id}/delete")
async def delete_topic(topic_id: int, db: AsyncSession = Depends(database.get_db)):
    topic = await db.get(Topic, topic_id)
    if topic is None:
        return _redirect("/sources", error="That topic no longer exists.")
    # Articles filed under it keep their scores and lose the label.
    await db.delete(topic)
    await db.commit()
    return _redirect("/sources", msg=f"Deleted topic {topic.name}.")


# --- Posts: drafts, approval, and what happened ---------------------------------


def _start_send(request: Request, post_ids: list[int]) -> None:
    """Send in the background: wake, wait, submit takes ten seconds or more."""
    task = asyncio.create_task(
        posting.send_posts(database.sessionmaker(), make_droplet(), post_ids)
    )
    tasks: set = request.app.state.send_tasks
    tasks.add(task)
    task.add_done_callback(tasks.discard)


#: How long the droplet's platform rules are trusted before the page asks again.
RULES_MAX_AGE = timedelta(minutes=10)
RULES_CHECKED_KEY = "droplet_platforms_checked"


async def _rules(db: AsyncSession) -> dict[str, drafting.PlatformRule]:
    """The platforms' limits and link placement, kept fresh from the droplet.

    Only the drafting job used to ask the droplet, so rules cached before it
    learnt Bluesky's link card went on counting a link inside the post: the
    counters and the length budget then stopped a post at about 200 characters
    on Bluesky for as long as no job had run since the droplet was updated. The
    attempt is made at most every ``RULES_MAX_AGE`` -- failures included, so a
    droplet that is off does not slow every page -- and a failed one just leaves
    the cached rules in use.
    """
    settings = get_settings()
    fetched = None
    if settings.posting_configured:
        checked = (await get_state(db, RULES_CHECKED_KEY)).get("at")
        try:
            due = checked is None or utcnow() - datetime.fromisoformat(checked) > RULES_MAX_AGE
        except ValueError:
            due = True
        if due:
            await set_state(db, RULES_CHECKED_KEY, {"at": utcnow().isoformat()})
            await db.commit()
            try:
                fetched = await make_droplet().platforms()
            except DropletError as exc:
                logger.info("Could not refresh the platform rules: %s", exc)
    return await drafting.platform_rules(db, settings, fetched)


PLATFORM_NAMES = {
    "bluesky": "Bluesky",
    "facebook": "Facebook Page",
    "instagram": "Instagram",
    "mastodon": "Mastodon",
    "reddit": "Reddit",
    "threads": "Threads",
}


def _counters(rules: dict[str, drafting.PlatformRule], names: list[str], link: str | None) -> dict:
    """Per platform: what its counter starts from and counts up to.

    Same arithmetic as ``drafting.text_budget``: the link's cost when it sits
    in the post, nothing when it goes in a comment or there is none. Hashtags
    are left out -- the droplet fits as many as there is room for.
    """
    counters = {}
    for name in names:
        rule = rules.get(name)
        if rule is None or rule.limit is None:
            continue
        counters[name] = {
            "limit": rule.limit,
            "link_cost": drafting.link_cost(name, link, rule) if link else 0,
            "threads": rule.threads,
        }
    return counters


def _platform_choices(rules: dict[str, drafting.PlatformRule], post: PublishedPost) -> list[str]:
    """The defaults, plus anything this post already targets -- and Instagram
    once it has a photo, since Instagram takes nothing without one."""
    names = list(get_settings().default_platforms)
    for name in post.platforms or {}:
        if name not in names:
            names.append(name)
    if post.images and "instagram" in rules and "instagram" not in names:
        names.append("instagram")
    return names


@app.get("/posts", response_class=HTMLResponse)
async def posts_page(request: Request, db: AsyncSession = Depends(database.get_db)):
    tab = request.query_params.get("tab")
    tab = tab if tab in POST_TABS else "drafts"
    # Scheduled posts read as a timetable: soonest first.
    order = (
        (PublishedPost.scheduled_for, PublishedPost.id)
        if tab == "scheduled"
        else (PublishedPost.approved_at.desc(), PublishedPost.id.desc())
    )
    rows = (
        await db.scalars(
            select(PublishedPost)
            .where(PublishedPost.status.in_(POST_TABS[tab]))
            .order_by(*order)
            .limit(100)
        )
    ).unique().all()
    counts = dict(
        (await db.execute(select(PublishedPost.status, func.count()).group_by(PublishedPost.status))).all()
    )
    rules = await _rules(db)
    cards = []
    for post in rows:
        platforms = list(post.platforms or {})
        kind = post_kind(post)
        link = post_link(post) if kind == "article" else None
        choices = _platform_choices(rules, post)
        text = threads.plain(post.text)
        parts = threads.parts_of(post.text)
        cards.append(
            {
                "post": post,
                "choices": choices,
                "counters": _counters(rules, choices, link),
                "images": media.images_of(post),
                "chosen": set(platforms),
                "budget": drafting.text_budget(link or "", platforms, rules) if platforms else None,
                # The longest single post: the whole text, or a thread's longest part.
                "length": max((len(p) for p in parts), default=len(text)),
                "kind": kind,
                "thread": threads.settings_of(post),
                "parts": len(parts),
                "part_texts": parts,
                "rating": post.article.latest_rating if post.article else None,
                "placement": {name: rules[name].link_placement for name in rules},
                "check": (post.results or {}).get("check") or {},
                "outcome": (post.results or {}).get("platforms") or {},
            }
        )
    settings = get_settings()
    return templates.TemplateResponse(
        request,
        "posts.html",
        {
            "ab_changes": ab.CHANGES,
            "ab_styles": ab.STYLES,
            "ab_gap": ab.DEFAULT_GAP_HOURS,
            "tab": tab,
            "cards": cards,
            "tab_counts": {
                name: sum(counts.get(s, 0) for s in statuses)
                for name, statuses in POST_TABS.items()
            },
            "posting_configured": settings.posting_configured,
            "wake_seconds": settings.droplet_wake_seconds,
            "threshold": settings.suggest_threshold,
            "quick_picks": QUICK_PICKS,
            "platform_names": PLATFORM_NAMES,
            "post_kinds": POST_KINDS,
            "style_note": await drafting.style_note(db),
            "max_style_note": drafting.MAX_STYLE_NOTE,
            "max_images": media.MAX_IMAGES,
            # The picker's floor; the server checks again, since min is advice.
            "schedule_min": format_local_input(utcnow() + posting.MIN_LEAD),
            "local_input": format_local_input,
            "msg": request.query_params.get("msg"),
            "error": request.query_params.get("error"),
        },
    )


async def _post_or_none(db: AsyncSession, post_id: int) -> PublishedPost | None:
    return await db.get(PublishedPost, post_id)


async def _save_form(db: AsyncSession, post: PublishedPost, form, *, sending: bool = False) -> None:
    """Apply the draft form, photos included. Raises posting.EditRejected.

    Every button on a draft submits the whole form, so a photo pasted in and
    then approved straight away is stored here like one saved first. Nothing
    is committed here: the route decides. Approve and Schedule commit what was
    applied even when they refuse to send, so the checks only sending makes
    come last, after the words and photos are on the post.
    """
    rules = await _rules(db)
    platforms = [p for p in form.getlist("platforms") if isinstance(p, str)]
    if "link" in form:
        link = (form.get("link") or "").strip()
        article_url = post.article.url if post.article else ""
        if link and normalise_url(link) is None:
            raise posting.EditRejected("The link must start with http:// or https://.")
        # The article's own address needs no copy; blank goes back to it.
        post.link = link[:2048] if link and link != article_url else None
    if form.get("kind") in POST_KINDS:
        await posting.check_kind(db, post, form.get("kind"))
        post.kind = form.get("kind")
    if "extra_links" in form:
        extra = []
        for line in str(form.get("extra_links") or "").splitlines():
            line = line.strip()
            if not line:
                continue
            if normalise_url(line) is None:
                raise posting.EditRejected(f"{line[:80]} is not an http(s) address.")
            if line not in extra:
                extra.append(line[:2048])
        if len(extra) > 9:
            raise posting.EditRejected("A post takes at most 10 links, the story's included.")
        post.extra_links = extra or None
    if any(key in form for key in ("thread_auto", "thread_numbered", "thread_link", "thread_shown")):
        post.thread = threads.from_form(form)
    posting.apply_edits(
        post,
        text=form.get("text") or "",
        hashtags=form.get("hashtags") or "",
        topic=form.get("topic") or "",
        platforms=platforms,
        link_placement={name: rules[name].link_placement for name in platforms if name in rules},
    )
    # Reasons count as starting a rating, so ticking them without an interest is
    # refused with a message rather than dropped unseen.
    if form.get("interest") or form.get("factuality") or form.getlist("reasons"):
        # The rating sits on the draft for a post that sends no link: rating
        # there is the same append-only rating as on Articles. Not committed
        # on its own, so a refused save does not keep half of the form.
        try:
            await article_service.rate_article(db, post.article_id, form.get("interest"),
                                               form.get("factuality"), form.get("feedback"),
                                               reasons=form.getlist("reasons"), commit=False)
        except article_service.RatingRejected as exc:
            raise posting.EditRejected(str(exc)) from exc
    try:
        await media.add_images(post, form.getlist("images"))
    except media.ImageRejected as exc:
        raise posting.EditRejected(str(exc)) from exc
    if sending:
        if post_kind(post) == "article" and links.is_google_news(post_link(post)):
            # Saved as a draft is fine; sent, it would link to Google, not the story.
            raise posting.EditRejected(links.NEEDS_LINK_NOTE)
        await posting.check_ready_to_send(db, post)


@app.post("/posts/{post_id}/save")
async def save_post(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="That draft can no longer be edited.")
    try:
        await _save_form(db, post, await request.form())
    except posting.EditRejected as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    await db.commit()
    return _redirect("/posts", msg="Saved.", anchor=f"p{post_id}")


@app.post("/settings/style-note")
async def save_style_note(request: Request, db: AsyncSession = Depends(database.get_db)):
    """The operator's own style rules, put in every draft and summary prompt."""
    await drafting.save_style_note(db, str((await request.form()).get("style_note") or ""))
    return _redirect("/posts", msg="Style note saved; it goes into every draft and summary from now on.")


@app.get("/posts/{post_id}/images/{name}")
async def post_image(post_id: int, name: str, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    listed = post is not None and any(e.get("file") == name for e in media.images_of(post))
    path = media.path_of(name) if listed else None
    if path is None:
        return PlainTextResponse("No such photo.", status_code=404)
    return FileResponse(path, media_type=media.CONTENT_TYPES.get(path.suffix))


@app.post("/posts/{post_id}/images/{name}/delete")
async def delete_post_image(post_id: int, name: str, request: Request,
                            db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="Photos can only be removed from a draft.")
    # The remove button sits inside the draft form, so this request carries the rest of
    # it too: keep those edits rather than throw them away.
    try:
        await _save_form(db, post, await request.form())
    except posting.EditRejected as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    if not media.remove_image(post, name):
        return _redirect("/posts", error="That photo is not on this post.", anchor=f"p{post_id}")
    await db.commit()
    return _redirect("/posts", msg="Photo removed.", anchor=f"p{post_id}")


@app.get("/api/ollama-models")
async def ollama_models():
    """The models Ollama has installed, for the "Try other models" fold."""
    settings = get_settings()
    async with make_web_client() as client:
        try:
            found = await scoring.installed_models(client, settings)
        except scoring.OllamaUnavailable as exc:
            return JSONResponse({"error": str(exc), "models": []})
    return JSONResponse({
        "models": [{"name": m.name, "size_gb": m.size_gb} for m in found],
        "default": (settings.draft_model or settings.ollama_model).strip(),
    })


@app.post("/posts/{post_id}/try-model")
async def try_model(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    """How one installed model would write this draft. Writes nothing."""
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft" or post.article is None:
        return JSONResponse({"error": "Only a draft of a story can be tried."}, status_code=404)
    if post_kind(post) == "commentary":
        return JSONResponse({"error": "Commentary is yours to write; there is no model to try."}, status_code=422)
    form = await request.form()
    model = (form.get("model") or "").strip()
    tone = form.get("tone") if form.get("tone") in tones.TONES else None
    settings = get_settings()
    async with make_web_client() as client:
        try:
            installed = {m.name for m in await scoring.installed_models(client, settings)}
            if model not in installed:
                return JSONResponse({"error": f"{model or 'That model'} is not installed in Ollama."}, status_code=422)
            # An empty GPU before and after, so each model is tried on its own (see
            # scoring.free_gpu). The time reported is the draft's, not the unloading.
            await scoring.free_gpu(client, settings)
            trial_client = OllamaClient(client, settings.model_copy(update={"ollama_model": model}))
            trial_client.fit_context = True  # as the real draft's client does
            try:
                trial = await drafting.trial_draft(
                    db, trial_client, settings, post.article, post, await _rules(db), tone=tone,
                )
            finally:
                await scoring.free_gpu(client, settings)
        except (scoring.OllamaUnavailable, scoring.OllamaError, fulltext.ArticleUnreadable) as exc:
            return JSONResponse({"model": model, "error": str(exc)})
    return JSONResponse({
        "model": trial.model, "seconds": round(trial.seconds, 1), "headline": trial.headline,
        "text": trial.text, "length": len(trial.text), "budget": trial.budget, "problems": trial.problems,
    })


@app.post("/posts/{post_id}/check")
async def check_post(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    """Save the edits and ask the droplet whether every platform would take it."""
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="That draft can no longer be edited.")
    try:
        await _save_form(db, post, await request.form())
        await db.commit()
        client = make_droplet()
        verdict = await posting.with_images(db, client, post, client.validate)
    except posting.EditRejected as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    except DropletRejected as exc:
        post.results = {**(post.results or {}), "check": exc.platforms}
        await db.commit()
        return _redirect("/posts", error="; ".join(exc.reasons()), anchor=f"p{post_id}")
    except DropletError as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    post.results = {**(post.results or {}), "check": verdict.get("platforms") or {}}
    await db.commit()
    if verdict.get("ok"):
        return _redirect("/posts", msg="Every platform would take this post.", anchor=f"p{post_id}")
    return _redirect("/posts", error="Not every platform would take it; see below.",
                     anchor=f"p{post_id}")


@app.post("/posts/{post_id}/approve")
async def approve_post(post_id: int, request: Request,
                       db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="That draft can no longer be approved.")
    if not get_settings().posting_configured:
        return _redirect("/posts", error="Posting is not set up: add DROPLET_URL and "
                                         "CURATOR_API_TOKEN to curator/.env.")
    try:
        await _save_form(db, post, await request.form(), sending=True)
    except posting.EditRejected as exc:
        # Kept as a draft with the edits: the page reloads, and words typed
        # before "rate the story first" must not be lost with it.
        await db.commit()
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    post.status = "sending"
    post.approved_at = utcnow()
    post.last_error = None
    await db.commit()
    _start_send(request, [post_id])
    seconds = get_settings().droplet_wake_seconds
    return _redirect(
        "/posts",
        msg=f"Sending: waking the droplet, {seconds:g}s pause, then posting. Refresh shortly.",
        anchor=f"p{post_id}",
    )


def _picked_time(form) -> datetime:
    """The time from a schedule form: a quick pick, else the date and time.

    Raises posting.EditRejected for no time, a malformed one, or one too soon.
    """
    pick = form.get("when")
    if pick in QUICK_PICKS:
        when = quick_pick(pick)
    else:
        try:
            when = parse_local_input(form.get("scheduled_for"))
        except ValueError as exc:
            raise posting.EditRejected("That is not a date and time.") from exc
    return posting.check_schedule_time(when)


@app.post("/posts/{post_id}/schedule")
async def schedule_post(post_id: int, request: Request,
                        db: AsyncSession = Depends(database.get_db)):
    """Approve for later: the droplet is handed the post now and holds it till then."""
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="That draft can no longer be scheduled.")
    if not get_settings().posting_configured:
        return _redirect("/posts", error="Posting is not set up: add DROPLET_URL and "
                                         "CURATOR_API_TOKEN to curator/.env.")
    form = await request.form()
    try:
        await _save_form(db, post, form, sending=True)
        when = _picked_time(form)
    except posting.EditRejected as exc:
        # The edits are kept even when the time is wrong.
        await db.commit()
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    post.scheduled_for = when
    post.status = "sending"
    post.approved_at = utcnow()
    post.last_error = None
    await db.commit()
    _start_send(request, [post_id])
    # It stays here, "Sending", for the wake pause; Scheduled would be empty.
    return _redirect(
        "/posts",
        msg=f"Handing it to the droplet to post {format_local(when)}. "
            "Refresh shortly and it moves to Scheduled.",
        anchor=f"p{post_id}",
    )


@app.post("/posts/{post_id}/ab")
async def make_ab_twin(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    """The other version of an A/B test, as a new draft beside this one."""
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="Only a draft can be made into an A/B test.")
    form = await request.form()
    try:
        # The button sits in the draft form: what was just typed or ticked counts.
        await _save_form(db, post, form)
    except posting.EditRejected as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    change = str(form.get("ab_change") or "")
    fields = {"change": change, "expectation": str(form.get("ab_expectation") or ""),
              "name": str(form.get("ab_name") or ""), "style": str(form.get("ab_style") or "")}
    try:
        if change == "wording":
            if problem := await ollama_ready():
                await db.commit()
                return _redirect("/posts", error=problem, anchor=f"p{post_id}")
            rules = await _rules(db)
            platform = next(iter(post.platforms or {}), None)
            rule = rules.get(platform)
            limit = (rule.limit - drafting.link_cost(platform, post_link(post) or "", rule)
                     if rule is not None and rule.limit else None)
            settings = get_settings()
            async with httpx.AsyncClient() as client:
                twin = await ab.make_twin(db, post, **fields, text_limit=limit,
                                          ollama=drafting.draft_client(client, settings))
        else:
            twin = await ab.make_twin(db, post, **fields)
    except (posting.EditRejected, scoring.OllamaError, scoring.OllamaUnavailable) as exc:
        await db.commit()  # the edits stand; only the twin was not made
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    await db.commit()
    return _redirect(
        "/posts",
        msg=f"Made version {twin.ab['label']} ({twin.ab['description']}) as post #{twin.id}. "
            "Check it, then schedule both from either one.",
        anchor=f"p{twin.id}",
    )


@app.post("/posts/{post_id}/ab/schedule")
async def schedule_ab_pair(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    """Both versions of an A/B test, some hours apart, the first slot alternating."""
    post = await _post_or_none(db, post_id)
    twin = await _post_or_none(db, ab.twin_id(post)) if post is not None and ab.twin_id(post) else None
    if post is None or twin is None or post.status != "draft" or twin.status != "draft":
        return _redirect("/posts", error="Both versions must still be drafts to schedule them together.")
    if not get_settings().posting_configured:
        return _redirect("/posts", error="Posting is not set up: add DROPLET_URL and "
                                         "CURATOR_API_TOKEN to curator/.env.")
    form = await request.form()
    try:
        await _save_form(db, post, form, sending=True)
        first_at = _picked_time(form)
        # The twin was not on this form: checked as it stands, before either goes.
        await posting.check_ready_to_send(db, twin)
        posting.payload_for(twin)
        if set(twin.platforms or {}) != set(post.platforms or {}):
            raise posting.EditRejected("Both versions must go to the same platform.")
    except posting.EditRejected as exc:
        await db.commit()
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    gap = _int_or_none(form.get("ab_gap_hours")) or ab.DEFAULT_GAP_HOURS
    times = await ab.pair_times(db, first_at, gap)
    now = utcnow()
    ids = []
    for version in (post, twin):
        version.scheduled_for = times[version.ab["label"]]
        version.status = "sending"
        version.approved_at = now
        version.last_error = None
        ids.append(version.id)
    await db.commit()
    _start_send(request, ids)
    first = min(times, key=times.get)
    second = "B" if first == "A" else "A"
    return _redirect(
        "/posts",
        msg=f"Handing both to the droplet: {first} at {format_local(times[first])}, "
            f"{second} at {format_local(times[second])}. The posting app's Tests page will compare them.",
        anchor=f"p{post_id}",
    )


@app.post("/posts/{post_id}/reschedule")
async def reschedule_post(post_id: int, request: Request,
                          db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "scheduled":
        return _redirect("/posts?tab=scheduled", error="Only a scheduled post can be moved.")
    try:
        when = _picked_time(await request.form())
        await posting.reschedule(db, make_droplet(), post, when)
    except posting.EditRejected as exc:
        return _redirect("/posts?tab=scheduled", error=str(exc), anchor=f"p{post_id}")
    except DropletError as exc:
        return _redirect("/posts?tab=scheduled", error=f"Could not move it: {exc}",
                         anchor=f"p{post_id}")
    return _redirect("/posts?tab=scheduled", msg=f"Moved to {format_local(when)}.",
                     anchor=f"p{post_id}")


@app.post("/posts/{post_id}/redraft")
async def redraft_post(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft" or post.article is None:
        return _redirect("/posts", error="That draft can no longer be rewritten.")
    # The button sits in the draft form: a kind just picked there is the one
    # to draft (switching a post to a summary and pressing Redraft), and the
    # tone and link picked there are the ones to write it in and read it from.
    form = await request.form()
    kind = form.get("kind")
    tone = form.get("tone") if form.get("tone") in tones.TONES else None
    if "link" in form:
        link = (form.get("link") or "").strip()
        if link and normalise_url(link) is None:
            return _redirect("/posts", error="The link must start with http:// or https://.",
                             anchor=f"p{post_id}")
        post.link = link[:2048] if link and link != post.article.url else None
    if kind in POST_KINDS:
        try:
            await posting.check_kind(db, post, kind)
        except posting.EditRejected as exc:
            return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
        post.kind = kind
    if post_kind(post) == "commentary":
        return _redirect("/posts", error="Commentary is yours to write; choose a summary to have one drafted.",
                         anchor=f"p{post_id}")
    if problem := await ollama_ready():
        return _redirect("/posts", error=problem, anchor=f"p{post_id}")
    settings = get_settings()
    async with httpx.AsyncClient() as client:
        try:
            await drafting.draft_for_article(
                db, drafting.draft_client(client, settings), settings, post.article,
                await _rules(db), post=post, tone=tone,
            )
        except fulltext.ArticleUnreadable as exc:
            return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
        except Exception as exc:  # Ollama down, model missing, a bad answer
            return _redirect("/posts", error=f"Could not redraft: {exc}", anchor=f"p{post_id}")
    return _redirect("/posts", msg="Redrafted.", anchor=f"p{post_id}")


@app.post("/posts/{post_id}/reject")
async def reject_post(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "draft":
        return _redirect("/posts", error="Only a draft can be rejected.")
    form = await request.form()
    try:
        await posting.reject(
            db, post, form.get("reason") or "", not_newsworthy=form.get("not_newsworthy") == "on",
            reasons=form.getlist("reasons"),
        )
    except article_service.RatingRejected as exc:
        return _redirect("/posts", error=str(exc), anchor=f"p{post_id}")
    return _redirect("/posts", msg="Rejected.")


@app.post("/posts/{post_id}/retry")
async def retry_post(post_id: int, request: Request, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status != "approved":
        return _redirect("/posts", error="Only a post waiting for the droplet can be resent.")
    post.status = "sending"
    await db.commit()
    _start_send(request, [post_id])
    return _redirect("/posts", msg="Sending again. Refresh shortly.", anchor=f"p{post_id}")


@app.post("/posts/{post_id}/cancel")
async def cancel_post(post_id: int, db: AsyncSession = Depends(database.get_db)):
    post = await _post_or_none(db, post_id)
    if post is None or post.status not in ("approved", "queued", "scheduled"):
        return _redirect("/posts?tab=sent", error="That post can no longer be cancelled.")
    scheduled = post.status == "scheduled"
    back = "/posts?tab=scheduled" if scheduled else "/posts?tab=sent"
    try:
        await posting.cancel(db, make_droplet(), post)
    except DropletError as exc:
        return _redirect(back, error=f"Could not cancel: {exc}")
    if scheduled:
        return _redirect("/posts", msg="Cancelled on the droplet; it is a draft again.",
                         anchor=f"p{post_id}")
    return _redirect(back, msg="Cancelled.")


@app.post("/posts/refresh")
async def refresh_posts(request: Request, db: AsyncSession = Depends(database.get_db)):
    tab = (await request.form()).get("tab")
    back = f"/posts?tab={tab}" if tab in POST_TABS else "/posts?tab=sent"
    try:
        still = await posting.refresh_statuses(db, make_droplet())
    except DropletError as exc:
        return _redirect(back, error=str(exc))
    return _redirect(back, msg=f"Updated. {still} still posting.")


@app.post("/articles/{article_id}/draft")
async def draft_article(article_id: int, request: Request,
                        db: AsyncSession = Depends(database.get_db)):
    """A draft for any article, including ones under the threshold.

    ``kind`` picks what it is: the model's post sharing the article (one per
    story), the model's summary for the operator's commentary, or a blank
    post for commentary alone. The last two can be made as often as wanted:
    a story can prompt more than one thought.
    """
    form = await request.form()
    kind = form.get("kind") or "article"
    tone = form.get("tone") if form.get("tone") in tones.TONES else None
    if kind not in POST_KINDS:
        return _redirect("/", error="Unknown kind of post.", anchor=f"a{article_id}")
    if kind == "article":
        existing = await posting.article_post_for(db, article_id)
        if existing:
            return _redirect("/posts", msg="This story already has a post.", anchor=f"p{existing}")
    article = await db.get(Article, article_id)
    if article is None:
        return _redirect("/", error="That article no longer exists.")
    if article.is_email:
        return _redirect("/?feed=email", error=private_mod.MESSAGE, anchor=f"a{article_id}")
    settings = get_settings()
    if kind == "commentary":
        post = await drafting.blank_post(db, settings, article, await _rules(db))
        return _redirect("/posts", msg="Write your post below.", anchor=f"p{post.id}")
    if problem := await ollama_ready():
        return _redirect("/", error=problem, anchor=f"a{article_id}")
    async with httpx.AsyncClient() as client:
        try:
            post = await drafting.draft_for_article(
                db, drafting.draft_client(client, settings), settings, article, await _rules(db),
                kind=kind, tone=tone,
            )
        except fulltext.ArticleUnreadable as exc:
            # The summary is kept, empty, with the reason: its Link box takes
            # another address (a gift link) for Redraft to read.
            return _redirect("/posts", error=str(exc), anchor=f"p{getattr(exc, 'post_id', '')}")
        except Exception as exc:
            return _redirect("/", error=f"Could not draft: {exc}", anchor=f"a{article_id}")
    return _redirect("/posts", msg="Drafted.", anchor=f"p{post.id}")
