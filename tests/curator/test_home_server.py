"""Running on the home server: login, allowed hosts, the posting app's two
addresses, the scoring window, Catch up, drafting switched off, the data folder."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from hub.curator import auth, crosstrends, jobs
from hub.curator import web as web_module
from hub.curator import window as score_window
from hub.curator.collection import get_state, set_state
from hub.curator.config import CuratorSettings, parse_window
from hub.curator.droplet import compose_url, droplet_origin
from hub.curator.models import ArticleScore, Trend
from hub.curator.scoring import OllamaClient, ScoringReport, score_pending
from hub.curator.timeutils import utcnow
from tests.curator.conftest import NOW, make_article, make_rated_source, mock_client

PASSWORD = "correct horse battery"
SECRET = "s" * 40
HOME = "192.168.1.208:8001"
#: NOW is 10:00 in Chicago (CDT): inside this window.
WINDOW = "07:00-12:00"
OUTSIDE = NOW + timedelta(hours=4)  # 14:00 Chicago
_HASH = auth.hash_password(PASSWORD)


def _settings(base, **update):
    return base.model_copy(update=update)


def _with_login(base, **update):
    return _settings(base, **{"curator_password_hash": _HASH, "curator_session_secret": SECRET,
                              "curator_allowed_hosts": HOME, **update})


def _query(response) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


# --- Settings --------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [
    ("", None),
    ("07:00-12:00", (time(7), time(12))),
    (" 7:30 \u2013 9:00 ", (time(7, 30), time(9))),  # an en dash, from autocorrect
    ("22:00-02:00", (time(22), time(2))),
    ("18:00-24:00", (time(18), time(0))),
])
def test_score_window_is_read(raw, expected):
    assert parse_window(raw) == expected


@pytest.mark.parametrize("raw", ["7-12", "07:00", "25:00-26:00", "07:00-07:00", "07:60-08:00", "morning"])
def test_a_bad_score_window_is_refused(raw):
    with pytest.raises(ValueError):
        parse_window(raw)


def test_the_data_folder_and_the_database_follow_each_other(tmp_path):
    only_dir = CuratorSettings(_env_file=None, curator_data_dir=tmp_path)
    assert only_dir.curator_db_path == tmp_path / "curator.db"
    only_db = CuratorSettings(_env_file=None, curator_db_path=tmp_path / "x" / "c.db")
    assert only_db.curator_data_dir == tmp_path / "x"
    both = CuratorSettings(_env_file=None, curator_data_dir=tmp_path / "d", curator_db_path=tmp_path / "e.db")
    assert (both.curator_data_dir, both.curator_db_path) == (tmp_path / "d", tmp_path / "e.db")


def test_photos_and_rating_files_live_in_the_data_folder(tmp_path, monkeypatch):
    from hub.curator import config, media
    from hub.curator.ratings import run

    monkeypatch.undo()  # the autouse fixture points media_dir at the test's folder
    configured = CuratorSettings(_env_file=None, curator_data_dir=tmp_path)
    monkeypatch.setattr(config, "get_settings", lambda: configured)
    monkeypatch.setattr(media, "get_settings", lambda: configured)
    assert media.media_dir() == tmp_path / "media"
    (tmp_path / "ratings").mkdir()
    (tmp_path / "ratings" / "mbfc.json").write_text("[]")
    monkeypatch.chdir(tmp_path)
    assert run.find_file(Path("elsewhere.json")) == Path("elsewhere.json")
    monkeypatch.chdir(Path(__file__).parent)
    assert run.find_file(Path("mbfc.json")) == tmp_path / "ratings" / "mbfc.json"
    assert run.load_file(Path("mbfc.json")) == []


def test_serve_refuses_to_open_the_page_without_a_password(settings):
    assert settings.serve_problems() == []
    assert any("CURATOR_ALLOWED_HOSTS" in p for p in _settings(settings, curator_allowed_hosts=HOME).serve_problems())
    assert any("CURATOR_HOST" in p for p in _settings(settings, curator_host="0.0.0.0").serve_problems())
    assert _with_login(settings, curator_host="0.0.0.0").serve_problems() == []
    assert any("SESSION_SECRET" in p for p in _with_login(settings, curator_session_secret="short").serve_problems())
    assert any("not one made" in p for p in _with_login(settings, curator_password_hash="hunter2").serve_problems())
    assert any("host:port" in p for p in _with_login(settings, curator_allowed_hosts="192.168.1.208").serve_problems())


def test_links_and_the_popup_origin_use_the_public_address(settings):
    split = _settings(settings, droplet_url="http://posting-app:8080",
                      droplet_public_url="https://post.cypherreport.com")
    assert droplet_origin(split) == "https://post.cypherreport.com"
    assert compose_url(split, "meme", words="x").startswith("https://post.cypherreport.com/compose?")
    # Unset, the public address is the API address, as before.
    one = _settings(settings, droplet_url="https://posts.example.com", droplet_public_url="")
    assert droplet_origin(one) == "https://posts.example.com"
    assert compose_url(one, "card", words="x").startswith("https://posts.example.com/compose?")


async def test_the_api_address_is_what_the_client_calls(settings):
    from hub.curator.droplet import DropletClient

    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    split = _settings(settings, droplet_url="http://posting-app:8080",
                      droplet_public_url="https://post.cypherreport.com", curator_api_token="t")
    await DropletClient(split, transport=httpx.MockTransport(handler)).wake()
    assert seen == ["http://posting-app:8080/health"]


# --- The password and the cookie --------------------------------------------------


def test_a_password_hash_checks_the_password_and_has_no_dollar_sign():
    assert "$" not in _HASH and _HASH.startswith("scrypt:")
    assert auth.verify_password(PASSWORD, _HASH)
    assert not auth.verify_password("wrong", _HASH)
    assert not auth.verify_password(PASSWORD, "scrypt:1:2:3")
    assert not auth.valid_hash("scrypt:4194304:8:1:AAAAAAAAAAA:AAAAAAAAAAAAAAAAAAAAAA")  # absurd cost


def test_a_session_is_signed_and_expires():
    now = 1_800_000_000.0
    token = auth.make_session(SECRET, _HASH, now)
    assert auth.session_valid(token, SECRET, _HASH, now + 3600)
    assert not auth.session_valid(token, SECRET, _HASH, now + auth.SESSION_DAYS * 86400 + 1)
    assert not auth.session_valid(token, "t" * 40, _HASH, now)  # a new secret logs out
    assert not auth.session_valid(token, SECRET, auth.hash_password("new password!!"), now)  # so does a new password
    version, issued, expires, signature = token.split(".")
    longer = f"{version}.{issued}.{int(expires) + 10**6}.{signature}"
    assert not auth.session_valid(longer, SECRET, _HASH, now)
    assert not auth.session_valid("", SECRET, _HASH, now)
    assert not auth.session_valid("garbage", SECRET, _HASH, now)


def test_the_throttle_counts_per_address_and_overall():
    clock = [0.0]
    throttle = auth.LoginThrottle(per_address=3, overall=5, window=600, clock=lambda: clock[0])
    for _ in range(3):
        assert throttle.wait_seconds("a") == 0
        throttle.failed("a")
    assert throttle.wait_seconds("a") == 600
    assert throttle.wait_seconds("b") == 0
    throttle.failed("b")
    throttle.failed("b")
    assert throttle.wait_seconds("c") == 600  # five in all
    clock[0] = 601
    assert throttle.wait_seconds("a") == 0 and throttle.wait_seconds("c") == 0
    throttle.failed("d")
    throttle.succeeded("d")
    assert "d" not in throttle._by_address


# --- The login on the page -----------------------------------------------------------


@pytest.fixture
def login(settings, monkeypatch):
    configured = _with_login(settings)
    monkeypatch.setattr(web_module, "get_settings", lambda: configured)
    monkeypatch.setattr(web_module, "login_throttle", auth.LoginThrottle())
    return configured


async def _log_in(client, password=PASSWORD, **headers):
    return await client.post("/login", data={"password": password, "next": "/posts"}, headers=headers)


async def test_without_a_login_every_page_and_post_is_refused(web, login):
    page = await web.get("/posts?tab=sent")
    assert page.status_code == 303 and _query(page) == {"next": "/posts?tab=sent"}
    assert (await web.post("/articles/1/rate", data={"interest": "5"})).status_code == 401
    assert (await web.post("/run/all")).status_code == 401
    assert (await web.get("/api/ollama-models")).status_code == 401
    assert (await web.get("/posts/1/images/x.jpg")).status_code == 303
    # What the login page needs, and Docker's health check, are open.
    assert (await web.get("/login")).status_code == 200
    assert (await web.get("/static/curator.css")).status_code == 200
    assert (await web.get("/healthz")).text == "ok"


async def test_logging_in_sets_a_cookie_only_this_site_sends(web, login):
    wrong = await _log_in(web, "nope")
    assert wrong.status_code == 303 and _query(wrong)["error"] == "Wrong password."
    assert auth.COOKIE_NAME not in wrong.cookies

    right = await _log_in(web)
    assert right.status_code == 303 and right.headers["location"] == "/posts"
    cookie = right.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
    assert "Secure" not in cookie  # plain http on the home network
    assert (await web.get("/posts")).status_code == 200
    assert (await web.get("/")).status_code == 200
    # Already in: the login page sends you on.
    assert (await web.get("/login?next=/ratings")).headers["location"] == "/ratings"


async def test_the_cookie_is_secure_over_https(db, settings, login):
    from hub.curator.jobs import CuratorScheduler
    from hub.curator.web import app

    app.state.scheduler = CuratorScheduler(settings)
    app.state.send_tasks = set()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://127.0.0.1:8001") as client:
        right = await _log_in(client)
    assert "Secure" in right.headers["set-cookie"]


async def test_logging_out_ends_the_session(web, login):
    await _log_in(web)
    out = await web.post("/logout")
    assert out.headers["location"].startswith("/login")
    assert (await web.get("/posts")).status_code == 303


async def test_a_forged_or_stale_cookie_is_not_a_login(web, login):
    web.cookies.set(auth.COOKIE_NAME, auth.make_session("x" * 40, _HASH, 1_800_000_000))
    assert (await web.get("/")).status_code == 303
    web.cookies.set(auth.COOKIE_NAME, auth.make_session(SECRET, _HASH, 1_000_000_000))  # long expired
    assert (await web.get("/")).status_code == 303


async def test_wrong_passwords_lock_the_login_for_a_while(web, login):
    for _ in range(5):
        await _log_in(web, "guess")
    locked = await _log_in(web)
    assert "Too many wrong passwords" in _query(locked)["error"]
    assert auth.COOKIE_NAME not in locked.cookies


async def test_the_login_sends_you_back_only_within_the_site(web, login):
    away = await web.post("/login", data={"password": PASSWORD, "next": "//evil.example/x"})
    assert away.headers["location"] == "/"


async def test_without_a_password_the_page_is_open_on_localhost_as_before(web):
    assert (await web.get("/posts")).status_code == 200
    assert (await web.get("/login")).headers["location"] == "/"


# --- Hosts --------------------------------------------------------------------------


@pytest.fixture
async def from_home(db, settings, login):
    from hub.curator.jobs import CuratorScheduler
    from hub.curator.web import app

    app.state.scheduler = CuratorScheduler(settings)
    app.state.send_tasks = set()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"http://{HOME}") as client:
        yield client


async def test_an_allowed_host_is_answered_with_the_port_it_names(from_home):
    assert (await from_home.get("/login")).status_code == 200
    assert (await from_home.get("/login", headers={"host": "192.168.1.208:9000"})).status_code == 403
    assert (await from_home.get("/login", headers={"host": "192.168.1.208"})).status_code == 403
    # A wrong host is refused before it is asked to log in.
    assert (await from_home.get("/", headers={"host": "evil.example"})).status_code == 403


async def test_a_post_from_another_site_is_refused_even_when_logged_in(from_home):
    origin = {"origin": f"http://{HOME}"}
    assert (await _log_in(from_home, **origin)).status_code == 303
    assert (await from_home.post("/run/collect", headers={"origin": "http://evil.example"})).status_code == 403
    assert (await from_home.post("/run/collect", headers={"origin": "http://192.168.1.208:9000"})).status_code == 403
    assert (await from_home.post("/run/collect", headers={"referer": f"https://{HOME}/"})).status_code == 303
    assert (await from_home.post("/logout", headers=origin)).status_code == 303


async def test_allowed_hosts_mean_nothing_without_a_password(web, settings, monkeypatch):
    open_page = _settings(settings, curator_allowed_hosts=HOME)
    monkeypatch.setattr(web_module, "get_settings", lambda: open_page)
    assert (await web.get("/", headers={"host": HOME})).status_code == 403


# --- The scoring window --------------------------------------------------------------


def test_inside_outside_and_the_end_of_the_window(settings):
    s = _settings(settings, score_window=WINDOW)
    assert score_window.in_window(s, NOW) and not score_window.in_window(s, OUTSIDE)
    assert score_window.window_end(s, NOW) == datetime(2026, 9, 29, 17, 0)  # noon CDT
    assert score_window.window_end(s, OUTSIDE) is None
    assert score_window.in_window(_settings(settings, score_window=""), OUTSIDE)
    night = _settings(settings, score_window="22:00-02:00")
    late = datetime(2026, 9, 30, 4, 30)  # 23:30 CDT
    assert score_window.in_window(night, late) and not score_window.in_window(night, NOW)
    assert score_window.window_end(night, late) == datetime(2026, 9, 30, 7, 0)  # 02:00 CDT next day


def test_the_next_check_is_on_the_half_hour_from_the_start(settings):
    s = _settings(settings, score_window="07:15-12:00")
    assert score_window.next_check(s, NOW) == datetime(2026, 9, 29, 15, 15)  # 10:15 CDT
    assert score_window.next_check(s, datetime(2026, 9, 29, 15, 15)) == datetime(2026, 9, 29, 15, 45)
    # After the window: tomorrow's start.
    assert score_window.next_check(s, OUTSIDE) == datetime(2026, 9, 30, 12, 15)
    assert score_window.next_check(_settings(settings, score_window=""), NOW) is None


async def test_outside_the_window_the_cycle_asks_ollama_nothing(db, settings, session):
    source = await make_rated_source(session)
    await make_article(session, source, "Fed holds rates")
    asked = []

    def handler(request):
        asked.append(request.url.path)
        return httpx.Response(200, json={"models": []})

    s = _settings(settings, score_window=WINDOW, drafts_per_cycle=0)
    report = await jobs.run_cycle(s, stages=("score", "foryou", "draft"), window=True, now=OUTSIDE,
                                  transport=httpx.MockTransport(handler))
    assert report.scoring is None and report.for_you is None
    assert any("wait for the scoring window (07:00-12:00)" in n for n in report.notes)
    assert asked == []
    # Named on purpose (not window=True), the same stage runs.
    named = await jobs.run_cycle(s, stages=("score",), now=OUTSIDE,
                                 transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert named.scoring is not None


async def test_outside_the_window_trend_clusters_are_matched_by_words(session, settings):
    session.add_all([
        Trend(source="bluesky", name="Powell speaks on rates", rank=1, category="general", detected_at=NOW),
        Trend(source="mastodon-tags", name="Powell rates", rank=1, category="general", detected_at=NOW),
    ])
    await session.commit()

    def nobody(request):
        raise AssertionError(f"Ollama was asked: {request.url}")

    async with mock_client(nobody) as client:
        report = await crosstrends.build_clusters(session, client, settings, now=NOW, use_ollama=False)
    assert report.method == "words" and "outside the scoring window" in report.note
    assert report.clusters == 1


async def test_inside_the_window_a_silent_ollama_leaves_the_queue_alone(db, settings, session):
    source = await make_rated_source(session)
    article = await make_article(session, source, "Fed holds rates")
    s = _settings(settings, score_window=WINDOW)
    report = await jobs.run_cycle(s, stages=("score",), window=True, now=NOW,
                                  transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert report.scoring is None and any("Ollama does not answer" in n for n in report.notes)
    await session.refresh(article)
    assert article.score_failures in (None, 0)


async def test_a_run_stops_when_the_window_closes(session, settings):
    source = await make_rated_source(session)
    await make_article(session, source, "Fed holds rates")

    def nobody(request):
        if request.url.path == "/api/embed":
            return httpx.Response(404, json={"error": "model not found"})
        raise AssertionError("scored after the window closed")

    async with mock_client(nobody) as client:
        report = await score_pending(session, OllamaClient(client, settings), limit=10, drain=True,
                                     now=NOW, until=utcnow() - timedelta(seconds=1))
    assert report.scored == 0 and "window closed" in report.stopped
    assert report.finished  # the window ending is not a failure
    assert await session.scalar(select(ArticleScore.id)) is None


async def test_drafting_off_asks_no_model(db, settings):
    asked = []
    report = await jobs.run_cycle(_settings(settings, drafts_per_cycle=0), stages=("draft",),
                                  transport=httpx.MockTransport(lambda r: asked.append(r) or httpx.Response(500)))
    assert report.drafting.skipped and "DRAFTS_PER_CYCLE=0" in report.drafting.skipped
    assert asked == []


async def test_with_a_window_drafting_runs_whenever_ollama_answers(db, settings):
    s = _settings(settings, score_window=WINDOW)
    down = await jobs.run_cycle(s, stages=("draft",), window=True, now=OUTSIDE,
                                transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    assert "drafting waits" in down.drafting.skipped

    up = await jobs.run_cycle(s, stages=("draft",), window=True, now=OUTSIDE,
                              transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"models": []})))
    assert up.drafting is not None and up.drafting.skipped is None


async def test_a_run_is_recorded_and_only_a_finished_one_counts(session):
    started = NOW - timedelta(minutes=5)
    await jobs.record_score_run(session, ScoringReport(scored=4), started, drained=True, now=NOW)
    done = await get_state(session, score_window.LAST_DONE_KEY)
    assert done["scored"] == 4 and done["finished"] == NOW.isoformat()

    halted = ScoringReport(scored=2, unavailable=3, ollama_halted=True, stopped="Ollama is off")
    await jobs.record_score_run(session, halted, started, drained=True, now=NOW + timedelta(hours=1))
    last = await get_state(session, score_window.LAST_RUN_KEY)
    assert (last["stopped"], last["complete"]) == ("Ollama is off", False)
    assert (await get_state(session, score_window.LAST_DONE_KEY))["finished"] == NOW.isoformat()

    # Every article failing for want of Ollama is not a finished run either,
    # nor is one batch asked for with --limit.
    assert not ScoringReport(unavailable=2).finished
    await jobs.record_score_run(session, ScoringReport(scored=9), started, drained=False, now=NOW + timedelta(hours=2))
    assert (await get_state(session, score_window.LAST_DONE_KEY))["scored"] == 4


async def test_the_window_check_scores_only_with_a_queue_and_an_answer(db, settings, monkeypatch):
    s = _settings(settings, score_window=WINDOW)
    scheduler = jobs.CuratorScheduler(s)
    ran = []

    async def cycle(stages=jobs.ALL_STAGES, *, window=False):
        ran.append((stages, window))

    async def answers(client, settings, timeout=3.0):
        return state["ollama"]

    async def waiting(settings):
        return state["queue"]

    state = {"ollama": True, "queue": 3}
    monkeypatch.setattr(scheduler, "cycle", cycle)
    monkeypatch.setattr(jobs, "ollama_answers", answers)
    monkeypatch.setattr(jobs, "score_queue_waiting", waiting)

    monkeypatch.setattr(jobs, "utcnow", lambda: OUTSIDE)
    await scheduler.window_check()
    monkeypatch.setattr(jobs, "utcnow", lambda: NOW)
    state["queue"] = 0
    await scheduler.window_check()
    state.update(queue=3, ollama=False)
    await scheduler.window_check()
    assert ran == []
    state["ollama"] = True
    await scheduler.window_check()
    assert ran == [(("score", "foryou", "draft"), True)]


async def test_the_scheduler_adds_the_half_hour_check_only_with_a_window(settings):
    with_window = jobs.CuratorScheduler(_settings(settings, score_window="07:15-12:00"))
    with_window.start()
    try:
        job = with_window.scheduler.get_job("score-window")
        assert job is not None and "15,45" in str(job.trigger)
        assert with_window.next_scoring(NOW) == datetime(2026, 9, 29, 15, 15)
    finally:
        with_window.shutdown()
    plain = jobs.CuratorScheduler(settings)
    plain.start()
    try:
        assert plain.scheduler.get_job("score-window") is None
        assert plain.next_scoring() is not None  # the next cycle
    finally:
        plain.shutdown()


# --- Catch up -------------------------------------------------------------------------


@pytest.fixture
def started(web, monkeypatch):
    from hub.curator.web import app

    calls = []

    async def cycle(stages=jobs.ALL_STAGES, *, window=False):
        calls.append((stages, window))

    monkeypatch.setattr(app.state.scheduler, "cycle", cycle)
    return calls


async def test_catch_up_scores_when_nothing_ran_today(web, started, session):
    await set_state(session, score_window.LAST_DONE_KEY,
                    {"finished": (utcnow() - timedelta(days=2)).isoformat(), "scored": 5})
    await session.commit()
    response = await web.post("/run/catch-up")
    assert "Catching up" in _query(response)["msg"]
    await web_module.app.state.run_task
    assert started == [(("score", "foryou"), False)]


async def test_catch_up_says_when_it_already_ran_today(web, started, session):
    await set_state(session, score_window.LAST_DONE_KEY, {"finished": utcnow().isoformat(), "scored": 12})
    await session.commit()
    response = await web.post("/run/catch-up")
    msg = _query(response)["msg"]
    assert "already ran today" in msg and "12 scored" in msg
    assert started == []


async def test_catch_up_waits_for_a_run_in_progress(web, started):
    async with web_module.app.state.scheduler.lock:
        response = await web.post("/run/catch-up")
    assert "in progress" in _query(response)["error"]
    assert started == []


async def test_the_score_button_is_replaced_by_catch_up(web, session):
    page = (await web.get("/")).text
    assert 'action="/run/catch-up"' in page and 'action="/run/score"' not in page
    assert "Scoring last finished never" in page and "Ollama does not answer" in page
    assert "Unknown step" in _query(await web.post("/run/score"))["error"]


async def test_the_page_shows_the_last_and_next_scoring(web, session, settings, monkeypatch):
    finished = utcnow() - timedelta(days=1)
    await set_state(session, score_window.LAST_DONE_KEY, {"finished": finished.isoformat(), "scored": 7})
    await set_state(session, score_window.LAST_RUN_KEY,
                    {"finished": utcnow().isoformat(), "stopped": "Ollama went away", "complete": False})
    await session.commit()
    s = _settings(settings, score_window=WINDOW)
    monkeypatch.setattr(web_module, "get_settings", lambda: s)
    monkeypatch.setattr(web_module.app.state.scheduler, "next_scoring", lambda now=None: NOW)
    page = (await web.get("/")).text
    assert "Scoring window 07:00-12:00" in page
    assert f"Scoring last finished {web_module.format_local(finished)} (7 scored)" in page
    assert "stopped early: Ollama went away" in page
    assert f"Next scoring {web_module.format_local(NOW)}, if anything is waiting" in page


# --- The command line ----------------------------------------------------------------


def test_hash_password_prints_both_settings(monkeypatch, capsys):
    from hub.curator import cli

    answers = iter([PASSWORD, PASSWORD])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["hash-password"]) == 0
    out = capsys.readouterr().out
    lines = dict(line.split("=", 1) for line in out.splitlines() if line.startswith("CURATOR_"))
    assert auth.verify_password(PASSWORD, lines["CURATOR_PASSWORD_HASH"])
    assert len(lines["CURATOR_SESSION_SECRET"]) >= 32


def test_hash_password_refuses_a_short_or_mismatched_one(monkeypatch, capsys):
    from hub.curator import cli

    monkeypatch.setattr("getpass.getpass", lambda prompt="": "short")
    assert cli.main(["hash-password"]) == 1
    answers = iter([PASSWORD, PASSWORD + "x"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))
    assert cli.main(["hash-password"]) == 1
    assert "CURATOR_PASSWORD_HASH" not in capsys.readouterr().out


async def test_the_window_check_leaves_unreadable_replies_to_the_cycle(db, session):
    from hub.curator.scoring import FAIL_REPLY

    source = await make_rated_source(session)
    article = await make_article(session, source, "Fed holds rates")
    assert await jobs.score_queue_waiting(None) == 1
    article.score_error_kind = FAIL_REPLY
    await session.commit()
    assert await jobs.score_queue_waiting(None) == 0


async def test_a_single_batch_is_not_shown_as_stopped_early(web, session):
    await set_state(session, score_window.LAST_RUN_KEY,
                    {"finished": utcnow().isoformat(), "stopped": None, "complete": False})
    await session.commit()
    assert "stopped early" not in (await web.get("/")).text
