"""The YouTube sign-in, client and probe, against a fake Google (nothing here reaches the internet)."""
import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from hub.metrics.config import Settings
from hub.metrics.youtube.client import (
    QuotaExceeded,
    YouTubeApiError,
    YouTubeAuthError,
    YouTubeClient,
)
from hub.metrics.youtube.probe import run_diagnosis, run_probe

SECRET = "client-secret-DO-NOT-LEAK"
REFRESH = "refresh-token-DO-NOT-LEAK"
ACCESS = "access-token-DO-NOT-LEAK"


def settings(**over):
    base = dict(_env_file=None, youtube_client_id="cid.apps.googleusercontent.com", youtube_client_secret=SECRET,
                youtube_refresh_token=REFRESH)
    return Settings(**{**base, **over})


class FakeGoogle:
    def __init__(self):
        self.calls, self.token_status, self.analytics_fail = [], 200, {}

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, request):
        url = str(request.url.copy_with(query=None))
        q = dict(request.url.params)
        self.calls.append((url, q, request.headers.get("authorization")))
        if url.endswith("/token"):
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})
            return httpx.Response(200, json={"access_token": ACCESS, "expires_in": 3600})
        if request.headers.get("authorization") != f"Bearer {ACCESS}":
            return httpx.Response(401, json={"error": {"code": 401, "message": "bad token", "errors": [{"reason": "authError"}]}})
        if url.endswith("/channels"):
            return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "My channel"},
                                  "statistics": {"videoCount": "3", "subscriberCount": "10", "viewCount": "99"},
                                  "contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]})
        if url.endswith("/playlistItems"):
            return httpx.Response(200, json={"items": [{"contentDetails": {"videoId": "vA"}}, {"contentDetails": {"videoId": "vB"}}]})
        if url.endswith("/videos"):
            return httpx.Response(200, json={"items": [
                {"id": "vA", "snippet": {"publishedAt": "2026-01-01T00:00:00Z", "title": "An old video", "liveBroadcastContent": "none"},
                 "contentDetails": {"duration": "PT45S"}, "status": {"privacyStatus": "public"}},
                {"id": "vB", "snippet": {"publishedAt": "2026-02-01T00:00:00Z", "title": "T" * 80}, "contentDetails": {"duration": "PT9M"},
                 "status": {"privacyStatus": "public"}}]})
        if url.endswith("/reports"):
            key = q.get("dimensions", "")
            if key in self.analytics_fail:
                status, reason, message = self.analytics_fail[key]
                return httpx.Response(status, json={"error": {"code": status, "message": message, "errors": [{"reason": reason}]}})
            return httpx.Response(200, json={"columnHeaders": [{"name": d} for d in key.split(",")] + [{"name": "views"}],
                                             "rows": [["x"] * len(key.split(",")) + [5]]})
        return httpx.Response(404, json={})


async def test_signs_in_once_and_sends_the_token():
    g = FakeGoogle()
    async with YouTubeClient(settings(), transport=g.transport()) as yt:
        await yt.data("channels", part="id", mine="true")
        await yt.analytics(ids="channel==MINE", metrics="views")
    tokens = [c for c in g.calls if c[0].endswith("/token")]
    assert len(tokens) == 1  # cached for the second call
    assert all(c[2] == f"Bearer {ACCESS}" for c in g.calls if not c[0].endswith("/token"))


async def test_a_revoked_grant_says_how_to_authorise_again():
    g = FakeGoogle()
    g.token_status = 400
    async with YouTubeClient(settings(), transport=g.transport()) as yt:
        with pytest.raises(YouTubeAuthError, match="youtube_auth.py"):
            await yt.data("channels", part="id")


async def test_a_wrong_client_secret_is_not_blamed_on_the_token():
    def handler(request):
        return httpx.Response(401, json={"error": "invalid_client", "error_description": "The provided client secret is invalid."})

    async with YouTubeClient(settings(), transport=httpx.MockTransport(handler)) as yt:
        with pytest.raises(YouTubeAuthError) as caught:
            await yt.data("channels", part="id")
    assert "YOUTUBE_CLIENT_SECRET" in str(caught.value)
    assert "youtube_auth.py" not in str(caught.value)  # signing in again would not fix it
    assert SECRET not in str(caught.value)


async def test_blank_settings_are_named_not_guessed():
    with pytest.raises(YouTubeAuthError, match="YOUTUBE_REFRESH_TOKEN"):
        YouTubeClient(settings(youtube_refresh_token=""))


async def test_quota_and_other_refusals_are_told_apart():
    g = FakeGoogle()
    g.analytics_fail = {"day": (403, "quotaExceeded", "spent"), "video": (400, "badRequest", "unsupported")}
    async with YouTubeClient(settings(), transport=g.transport()) as yt:
        with pytest.raises(QuotaExceeded):
            await yt.analytics(dimensions="day")
        with pytest.raises(YouTubeApiError) as caught:
            await yt.analytics(dimensions="video")
    assert not isinstance(caught.value, QuotaExceeded) and caught.value.status == 400


async def test_the_probe_reports_each_case_and_survives_a_refused_one():
    g = FakeGoogle()
    g.analytics_fail = {"video,day": (400, "badRequest", "The query is not supported.")}
    text = await run_probe(settings(), transport=g.transport(), today=datetime(2026, 10, 30, tzinfo=UTC))
    assert "My channel" in text and "videos=3" in text
    assert "PT45S" in text  # the duration is how a Short may be guessed
    assert "REFUSED: HTTP 400 badRequest: The query is not supported." in text
    assert "## K. 90 days of channel totals by day" in text  # it carried on after the refusal
    assert text.count("OK  columns") >= 8
    assert "T" * 80 not in text  # long titles are clipped
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in text


async def test_the_probe_uses_an_old_video_for_the_single_video_reports():
    g = FakeGoogle()
    await run_probe(settings(), transport=g.transport(), today=datetime(2026, 10, 30, tzinfo=UTC))
    filters = [c[1].get("filters", "") for c in g.calls if c[0].endswith("/reports")]
    assert any("video==vA" in f for f in filters)


def _auth_script():
    path = Path(__file__).resolve().parents[2] / "scripts" / "metrics" / "youtube_auth.py"
    spec = importlib.util.spec_from_file_location("youtube_auth", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pkce_challenge_matches_the_rfc_7636_example():
    # RFC 7636 appendix B.
    assert _auth_script().pkce_challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk") == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_the_consent_url_asks_for_read_only_scopes_and_a_refresh_token():
    from urllib.parse import parse_qs, urlsplit

    q = parse_qs(urlsplit(_auth_script().auth_url("cid", "http://127.0.0.1:5555", "st", "v" * 50)).query)
    assert q["scope"][0].split() == ["https://www.googleapis.com/auth/youtube.readonly",
                                     "https://www.googleapis.com/auth/yt-analytics.readonly"]
    assert (q["access_type"], q["prompt"], q["code_challenge_method"]) == (["offline"], ["consent"], ["S256"])
    assert q["redirect_uri"] == ["http://127.0.0.1:5555"] and q["state"] == ["st"]


async def test_round_two_asks_each_question_and_never_prints_a_secret():
    g = FakeGoogle()
    text = await run_probe(settings(), transport=g.transport(), today=datetime(2026, 10, 30, tzinfo=UTC), round_no=2)
    for label in ("L25.", "L50.", "L100.", "L200.", "M.", "N. videos filtered to creatorContentType==shorts",
                  "N. videos filtered to creatorContentType==SHORTS", "O.", "P.", "Q.", "R.", "S.", "T.", "U.", "V.", "W."):
        assert f"## {label}" in text, label
    assert "round 2" in text
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in text
    filters = [c[1].get("filters", "") for c in g.calls if c[0].endswith("/reports")]
    assert any(f.startswith("video==vA,vB") for f in filters)  # the batch tests send the ids it listed
    assert any("audienceType==ORGANIC" in f for f in filters)


async def test_a_server_error_is_retried_then_told_with_what_was_asked(monkeypatch):
    from hub.metrics.youtube import client as client_module

    monkeypatch.setattr(client_module, "RETRY_DELAYS", (0.0, 0.0))
    g = FakeGoogle()
    calls = {"n": 0}
    original = g.handle

    def handler(request):
        if str(request.url).startswith("https://youtubeanalytics"):
            calls["n"] += 1
            return httpx.Response(500, json={"error": {"code": 500, "message": "An internal error has occurred.",
                                                       "errors": [{"reason": "internalError"}]}})
        return original(request)

    async with YouTubeClient(settings(), transport=httpx.MockTransport(handler)) as yt:
        with pytest.raises(YouTubeApiError) as caught:
            await yt.analytics(dimensions="video,day", filters="video==" + ",".join(f"id{i:09d}" for i in range(100)),
                               startDate="2026-01-01", endDate="2026-10-29")
    assert calls["n"] == 3  # the call and both retries
    text = str(caught.value)
    assert "HTTP 500 internalError" in text and "dimensions=video,day" in text and "(100 ids)" in text
    assert "id000000042" not in text  # a long id list is summarised, not dumped
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in text


async def test_a_refusal_is_not_retried(monkeypatch):
    from hub.metrics.youtube import client as client_module

    monkeypatch.setattr(client_module, "RETRY_DELAYS", (0.0, 0.0))
    g = FakeGoogle()
    g.analytics_fail = {"day": (400, "badRequest", "unsupported")}
    async with YouTubeClient(settings(), transport=g.transport()) as yt:
        with pytest.raises(YouTubeApiError):
            await yt.analytics(dimensions="day")
    assert len([c for c in g.calls if c[0].endswith("/reports")]) == 1


async def test_the_diagnosis_runs_each_detail_query_several_ways_and_names_the_video():
    g = FakeGoogle()
    text = await run_diagnosis(settings(), "vA", transport=g.transport(), today=datetime(2026, 10, 30, tzinfo=UTC))
    assert "video vA published 2026-01-01" in text
    for label in ("1. traffic source types, lifetime, no maxResults", "2. referring sites, lifetime, maxResults=25",
                  "3. search terms, lifetime, maxResults=200", "4a. retention, lifetime", "4b. retention, last 90 days", "6. daily numbers"):
        assert f"## {label}" in text, label
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in text
    reports = [c[1] for c in g.calls if c[0].endswith("/reports")]
    assert all(r["filters"].startswith("video==vA") for r in reports)
    assert {r.get("maxResults") for r in reports} == {None, "25", "200"}


async def test_round_four_asks_about_engaged_views_and_the_audience_and_never_prints_a_secret():
    g = FakeGoogle()
    g.analytics_fail = {"day,country": (400, "badRequest", "The query is not supported.")}
    text = await run_probe(settings(), transport=g.transport(), today=datetime(2026, 10, 30, tzinfo=UTC), round_no=4)
    for label in ("X1.", "X2.", "X3.", "Y1.", "Y2.", "Y3.", "Z1.", "Z2.", "Z3.", "D1.", "D2.", "D3.", "A1.", "A2.", "T1.", "T2."):
        assert f"## {label}" in text, label
    assert "round 4" in text and "REFUSED: HTTP 400" in text  # one refused shape does not stop the rest
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in text
    asked = [(c[1].get("dimensions"), c[1].get("metrics")) for c in g.calls if c[0].endswith("/reports")]
    assert ("day", "views,engagedViews") in asked and ("ageGroup,gender", "viewerPercentage") in asked
