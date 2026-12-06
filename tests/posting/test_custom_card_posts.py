"""The quote-card-from-your-own-image post: Compose, preview, sending, cleanup."""

from __future__ import annotations

import io
import os
import time
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import func, select

from hub.posting.config import settings
from hub.posting.models import PublishedPost, Quote, ScheduledPost
from hub.posting.services import housekeeping, posting_service, settings_service
from hub.posting.services.content_builder import (
    ContentUnavailable,
    build_content,
    public_image_path,
)
from hub.posting.services.image_service import render_custom_card_sync
from hub.posting.services.platforms.base import PostResult
from hub.posting.services.platforms.dryrun import DryRunAdapter
from hub.posting.timeutils import utcnow


@pytest.fixture(autouse=True)
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


@pytest_asyncio.fixture
async def client(engine, monkeypatch):
    from hub.posting import main as app_main
    from hub.posting import security

    async def noop():
        return None

    monkeypatch.setattr(app_main.scheduler_service, "start", noop)
    monkeypatch.setattr(app_main.scheduler_service, "stop", noop)
    monkeypatch.setattr(app_main, "dispose_engine", noop)
    monkeypatch.setattr(
        security.settings, "admin_password_hash", security.hash_password("test-pw")
    )
    async with AsyncClient(
        transport=ASGITransport(app=app_main.app),
        base_url="http://testserver",
        follow_redirects=False,
    ) as c:
        await c.post("/login", data={"password": "test-pw", "next": "/"})
        yield c


def _jpeg(colour=(200, 40, 40), size=(900, 600)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "JPEG")
    return buffer.getvalue()


FIELDS = {
    "card_text": "Words to live by, typed by hand.",
    "card_attribution": "Me",
    "card_layout": "overlay",
    "card_shape": "square",
    "card_darkness": "2",
    "card_position": "center",
    "card_palette": "theme",
}


def _file(name="p.jpg", data=None):
    return ("images", (name, data or _jpeg(), "image/jpeg"))


# --- login ---


async def test_the_preview_needs_a_login(engine):
    from hub.posting import main as app_main

    async with AsyncClient(
        transport=ASGITransport(app=app_main.app), base_url="http://testserver",
        follow_redirects=False,
    ) as anonymous:
        response = await anonymous.post("/api/compose/card-preview", data=FIELDS)
    assert response.status_code in (303, 401, 403)


# --- the preview ---


async def test_a_preview_renders_and_returns_a_token_and_a_url(client, media):
    response = await client.post("/api/compose/card-preview", data=FIELDS, files=[_file()])
    assert response.status_code == 200
    data = response.json()
    assert data["ok"] and data["fits"] and len(data["token"]) == 32
    assert data["url"].startswith(f"/media/generated/preview-{data['token']}.jpg")

    rendered = media / "generated" / f"preview-{data['token']}.jpg"
    assert rendered.is_file()
    with Image.open(rendered) as image:
        assert image.size == (1080, 1080)
    # The photo waits under its token, in the private scratch folder.
    assert list((media / "uploads" / "previews").glob(f"{data['token']}.*"))


async def test_later_tweaks_use_the_token_not_the_file(client, media):
    first = (await client.post("/api/compose/card-preview", data=FIELDS, files=[_file()])).json()

    tweak = await client.post(
        "/api/compose/card-preview",
        data={**FIELDS, "card_shape": "portrait", "preview_token": first["token"]},
    )
    assert tweak.status_code == 200 and tweak.json()["token"] == first["token"]
    with Image.open(media / "generated" / f"preview-{first['token']}.jpg") as image:
        assert image.size == (1080, 1350)  # the same photo, re-drawn in the new shape
    assert len(list((media / "uploads" / "previews").glob("*"))) == 1


@pytest.mark.parametrize(
    "token",
    ["../../etc/passwd", "../" + "a" * 29, "A" * 32, "a" * 31, "a" * 33, "", "z" * 32,
     "a" * 32],  # the last is well-formed but names nothing
)
async def test_a_forged_or_unknown_token_is_refused(client, media, token):
    response = await client.post(
        "/api/compose/card-preview", data={**FIELDS, "preview_token": token}
    )
    assert response.status_code == 400 and "photo" in response.json()["error"].lower()
    assert list((media / "generated").glob("preview-*")) == []


async def test_a_token_cannot_reach_files_outside_the_scratch_folder(client, media):
    secret = media / "uploads" / "private.jpg"
    secret.write_bytes(_jpeg())
    response = await client.post(
        "/api/compose/card-preview", data={**FIELDS, "preview_token": "private"}
    )
    assert response.status_code == 400


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"card_text": "   "}, "Type the quote"),
        ({"card_text": "x" * 601}, "over 600"),
        ({"card_layout": "diagonal"}, "layout"),
    ],
)
async def test_bad_card_fields_are_refused(client, change, fragment):
    response = await client.post(
        "/api/compose/card-preview", data={**FIELDS, **change}, files=[_file()]
    )
    assert response.status_code == 400 and fragment.lower() in response.json()["error"].lower()


async def test_a_non_image_upload_is_refused_and_leaves_nothing(client, media):
    response = await client.post(
        "/api/compose/card-preview", data=FIELDS,
        files=[("images", ("x.jpg", b"definitely not an image", "image/jpeg"))],
    )
    assert response.status_code == 400
    assert list((media / "uploads" / "previews").glob("*")) == []


async def test_a_card_that_cannot_fit_is_reported_as_a_warning(client):
    response = await client.post(
        "/api/compose/card-preview", data={**FIELDS, "card_text": "x" * 400}, files=[_file()]
    )
    data = response.json()
    assert response.status_code == 200 and data["fits"] is False and data["warning"]


async def test_the_preview_uses_the_chosen_saved_palette(client, session, media):
    await settings_service.save_card_preset(session, "Sunset", "#200000", "#ffaa00")
    plain = (await client.post(
        "/api/compose/card-preview", data={**FIELDS, "card_layout": "split"}, files=[_file()]
    )).json()
    themed = (await client.post(
        "/api/compose/card-preview",
        data={**FIELDS, "card_layout": "split", "card_duotone": "on",
              "card_palette": "preset:Sunset", "preview_token": plain["token"]},
    )).json()
    assert themed["ok"]
    with Image.open(media / "generated" / f"preview-{themed['token']}.jpg") as image:
        r, g, b = image.convert("RGB").resize((1, 1)).getpixel((0, 0))
    assert r > b  # warm palette, not the default blue

    gone = await client.post(
        "/api/compose/card-preview",
        data={**FIELDS, "card_palette": "preset:Deleted", "preview_token": plain["token"]},
    )
    assert gone.status_code == 400 and "no longer exists" in gone.json()["error"]


# --- Compose ---


def _compose(**extra):
    return {
        "content_type": "custom_card", "platforms": "bluesky",
        "scheduled_time": "2099-01-01T09:00", "custom_text": "A caption of my own.",
        **FIELDS, **extra,
    }


async def _only_post(session) -> ScheduledPost:
    await session.rollback()
    return (await session.execute(select(ScheduledPost))).scalars().one()


async def test_a_card_can_be_composed_with_a_file(client, session, media):
    response = await client.post("/compose", data=_compose(), files=[_file()])
    assert response.status_code == 303 and "created" in response.headers["location"]

    post = await _only_post(session)
    assert post.content_type == "custom_card" and post.quote_id is None
    assert post.custom_text == "A caption of my own."
    card = post.options["card"]
    assert card["text"] == FIELDS["card_text"] and card["layout"] == "overlay"
    assert card["shadow"].startswith("#") and card["add_hashtags"] is False
    assert len(post.options["image_paths"]) == 1
    assert Path(post.options["image_paths"][0]).parent == media / "uploads"
    # Nothing was left behind by the draw-it-once check.
    assert list((media / "generated").glob("preview-check-*")) == []


async def test_a_card_can_be_composed_from_the_previewed_photo(client, session, media):
    token = (await client.post(
        "/api/compose/card-preview", data=FIELDS, files=[_file()]
    )).json()["token"]

    response = await client.post("/compose", data=_compose(preview_token=token))
    assert response.status_code == 303 and "created" in response.headers["location"]

    post = await _only_post(session)
    moved = Path(post.options["image_paths"][0])
    assert moved.parent == media / "uploads" and moved.is_file()  # now the post's own
    assert not list((media / "uploads" / "previews").glob(f"{token}.*"))  # left the scratch folder


async def test_colours_are_frozen_into_the_post(client, session):
    await client.post("/compose", data=_compose(card_duotone="on"), files=[_file()])
    theme = await settings_service.get_card_theme(session)
    saved = (await _only_post(session)).options["card"]
    assert (saved["shadow"], saved["highlight"]) == (theme.shadow_hex, theme.highlight_hex)

    await settings_service.save_card_theme(
        session, settings_service.CardTheme(shadow_hex="#000000", highlight_hex="#ffffff")
    )
    again = (await _only_post(session)).options["card"]
    assert again["shadow"] == saved["shadow"]  # a later Settings change does not restyle it


@pytest.mark.parametrize(
    ("data", "files", "fragment"),
    [
        ({}, [], "Choose the photo"),
        ({"card_text": ""}, "file", "Type the quote"),
        ({"recurrence": "0 9 * * *"}, "file", "cannot repeat"),
        ({"card_text": "x" * 400}, "file", "too long"),
        ({"preview_token": "../../x"}, [], "Choose the photo"),
    ],
)
async def test_a_bad_card_is_refused_and_leaves_no_files(client, session, media, data, files, fragment):
    upload = [_file()] if files == "file" else None
    response = await client.post("/compose", data=_compose(**data), files=upload)
    assert response.status_code == 303 and "error" in response.headers["location"]
    assert fragment.lower() in response.headers["location"].lower().replace("+", " ")
    assert (await session.execute(select(func.count(ScheduledPost.id)))).scalar_one() == 0
    assert [p for p in (media / "uploads").glob("*") if p.is_file()] == []


async def test_two_photos_are_refused(client):
    response = await client.post(
        "/compose", data=_compose(), files=[_file("a.jpg"), _file("b.jpg")]
    )
    assert "exactly+one" in response.headers["location"].lower() or "one photo" in response.headers["location"].lower()


async def test_composing_never_touches_the_quotes_table(client, session):
    before = (await session.execute(select(func.count(Quote.id)))).scalar_one()
    await client.post("/compose", data=_compose(), files=[_file()])
    await session.rollback()
    assert (await session.execute(select(func.count(Quote.id)))).scalar_one() == before


async def test_the_compose_page_offers_the_card_maker_without_a_post_type(client):
    """The card is made in a dialog beside the meme maker and joins the post as
    a photo, so there is no "card" kind to choose."""
    page = await client.get("/compose")
    assert 'value="custom_card"' not in page.text
    assert 'id="make-quote-card"' in page.text and 'id="quote-card"' in page.text
    assert 'id="qc-form"' in page.text and 'name="card_text"' in page.text
    assert "Sunset" not in page.text  # no such preset yet
    assert "Blue" in page.text and "Black &amp; White" in page.text  # the built-in presets
    # Its fields are outside the post's own form, so none is submitted with the post.
    post_form = page.text.split('<form method="post" action="/compose"')[1].split("</form>")[0]
    assert 'name="card_text"' not in post_form


async def test_a_card_made_in_the_dialog_joins_a_post_as_an_ordinary_photo(client, session, media):
    """Preview the card, then post the picture it drew as a photo of a normal post."""
    preview = await client.post(
        "/api/compose/card-preview",
        data={"card_text": "Be the change.", "card_attribution": "Gandhi", "card_shape": "square",
              "card_layout": "overlay"},
        files=[_file()],
    )
    assert preview.status_code == 200 and preview.json()["fits"]
    drawn = await client.get(preview.json()["url"])
    assert drawn.status_code == 200 and drawn.content[:2] == b"\xff\xd8"

    response = await client.post(
        "/compose",
        data={"content_type": "custom_text", "platforms": "bluesky", "custom_text": "Today's quote",
              "scheduled_time": "2099-01-01T09:00"},
        files=[("images", ("quote-card.jpg", drawn.content, "image/jpeg"))],
    )
    assert response.status_code == 303 and "created" in response.headers["location"]
    post = (await session.execute(select(ScheduledPost))).scalar_one()
    assert post.content_type == "custom_text" and len(post.options["image_paths"]) == 1


# --- sending ---


class _Recorder(DryRunAdapter):
    def __init__(self, name, limit=2200, **flags):
        super().__init__(None)
        self.name = name
        self.display_name = name
        self.max_text_length = limit
        self.uses_hashtags = flags.get("uses_hashtags", True)
        self.topic_option = flags.get("topic_option")
        self.sent = None
        self.images = None

    async def post(self, content, options=None):
        self.sent, self.images = content.text, list(content.image_paths)
        self.alt = content.image_alt
        return PostResult(external_id=f"{self.name}-1", url=f"https://{self.name}.test/1", response={})


async def _card_post(session, media, *, add_hashtags=False, caption="My own caption.", layout="overlay",
                     platforms=None, photo=True):
    source = media / "uploads" / "source.jpg"
    if photo:
        source.write_bytes(_jpeg())
    post = ScheduledPost(
        source="manual", content_type="custom_card", custom_text=caption,
        platforms={name: {} for name in (platforms or ["big"])}, scheduled_time=utcnow(),
        status="processing", cooldown_days=0, max_retries=0,
        options={
            "image_paths": [str(source)],
            "card": {"text": "Words to live by.", "attribution": "Me", "layout": layout,
                     "shape": "square", "duotone": True, "shadow": "#101020",
                     "highlight": "#a0c0f0", "darkness": 2, "position": "center",
                     "add_hashtags": add_hashtags},
        },
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    return post


def _use(monkeypatch, adapters):
    async def fake(session, platform, *, force_dry_run=False):
        return adapters[platform]

    monkeypatch.setattr(posting_service.registry, "get_adapter", fake)


async def test_the_caption_goes_out_as_written_with_the_card_as_the_image(session, media, monkeypatch):
    post = await _card_post(session, media)
    post_id = post.id
    adapter = _Recorder("big")
    _use(monkeypatch, {"big": adapter})

    outcome = await posting_service.execute_post(session, post)

    assert outcome.status == "posted"
    assert adapter.sent == "My own caption."  # no hashtags unless asked
    assert adapter.images == [public_image_path(post_id)]
    assert adapter.alt == "Words to live by. — Me"


async def test_hashtags_are_added_only_when_ticked_and_fitted_per_platform(session, media, monkeypatch):
    post = await _card_post(session, media, add_hashtags=True, platforms=["big", "small", "threads"])
    adapters = {
        "big": _Recorder("big"),
        "small": _Recorder("small", limit=len("My own caption.") + 2 + len("#wordstoliveby")),
        "threads": _Recorder("threads", uses_hashtags=False, topic_option="topic_tag"),
    }
    _use(monkeypatch, adapters)

    await posting_service.execute_post(session, post)

    assert adapters["big"].sent == "My own caption.\n\n#wordstoliveby #quote #qotd"  # no label tag
    assert adapters["small"].sent.endswith("#wordstoliveby") and "#quote" not in adapters["small"].sent
    assert "#" not in adapters["threads"].sent


async def test_history_records_the_words_and_the_design_without_a_quote_row(session, media, monkeypatch):
    post = await _card_post(session, media, layout="split")
    _use(monkeypatch, {"big": _Recorder("big")})
    before = (await session.execute(select(func.count(Quote.id)))).scalar_one()

    await posting_service.execute_post(session, post)

    await session.rollback()
    row = (await session.execute(select(PublishedPost))).scalars().one()
    assert row.content_type == "custom_card" and row.quote_id is None
    assert row.quote_text == "Words to live by." and row.author_name == "Me"
    assert row.card_theme == "#101020|#a0c0f0" and row.card_preset == "square"
    # "split" is the name stored before there were four; it reads as split_left.
    design = row.extra["card"]
    assert design["layout"] == "split_left" and design["duotone"] is True
    assert design["darkness"] == 2 and design["position"] == "center"
    assert design["negative"] is False and design["text_cell"] == "auto"
    assert row.image_count == 1
    assert (await session.execute(select(func.count(Quote.id)))).scalar_one() == before


async def test_files_go_after_a_full_post_and_stay_for_a_partial_one(session, media, monkeypatch):
    from tests.posting.test_posting import FailingAdapter

    ok = await _card_post(session, media)
    ok_id = ok.id
    source = Path(ok.options["image_paths"][0])
    _use(monkeypatch, {"big": _Recorder("big")})
    await posting_service.execute_post(session, ok)
    await posting_service.clear_post_media(session, ok_id)  # the job, a minute later
    assert not source.exists() and not public_image_path(ok_id).exists()

    partial = await _card_post(session, media, platforms=["big", "bad"])
    partial_id = partial.id
    source = Path(partial.options["image_paths"][0])
    _use(monkeypatch, {"big": _Recorder("big"), "bad": FailingAdapter("bad", retryable=False)})
    outcome = await posting_service.execute_post(session, partial)
    assert outcome.status == "partial"
    assert source.exists() and public_image_path(partial_id).exists()  # a retry needs them


async def test_a_retry_reuses_the_card_it_already_drew(session, media):
    post = await _card_post(session, media)
    await build_content(session, post)
    card = public_image_path(post.id)
    stamp = card.stat().st_mtime_ns

    Path(post.options["image_paths"][0]).unlink()  # the original is no longer needed
    content, _ = await build_content(session, post)
    assert content.image_paths == [card] and card.stat().st_mtime_ns == stamp


async def test_the_photo_missing_or_unreadable_is_reported_not_crashed(session, media):
    gone = await _card_post(session, media, photo=False)
    with pytest.raises(ContentUnavailable, match="missing from disk"):
        await build_content(session, gone)

    bad = await _card_post(session, media)
    Path(bad.options["image_paths"][0]).write_bytes(b"corrupt")
    with pytest.raises(ContentUnavailable, match="could not be read"):
        await build_content(session, bad)


async def test_the_sent_card_is_byte_for_byte_what_the_preview_showed(client, session, media):
    for layout in ("overlay", "split"):
        token = (await client.post(
            "/api/compose/card-preview",
            data={**FIELDS, "card_layout": layout, "card_duotone": "on"},
            files=[_file(data=_jpeg((30, 140, 90), (1000, 700)))],
        )).json()["token"]
        previewed = (media / "generated" / f"preview-{token}.jpg").read_bytes()

        await client.post(
            "/compose",
            data=_compose(card_layout=layout, card_duotone="on", preview_token=token),
        )
        await session.rollback()
        post = (await session.execute(
            select(ScheduledPost).order_by(ScheduledPost.id.desc()).limit(1)
        )).scalars().first()

        await build_content(session, post)  # what the send draws, before anything is deleted
        sent = public_image_path(post.id).read_bytes()

        assert sent == previewed, f"{layout}: the posted card differs from the preview"


# --- cleanup of preview scratch ---


def _aged(path: Path, hours: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))
    return path


async def test_preview_scratch_is_pruned_after_a_day_whatever_days_says(session, media):
    old_photo = _aged(media / "uploads" / "previews" / ("a" * 32 + ".jpg"), 30)
    old_render = _aged(media / "generated" / ("preview-" + "a" * 32 + ".jpg"), 30)
    fresh_photo = _aged(media / "uploads" / "previews" / ("b" * 32 + ".jpg"), 2)
    fresh_render = _aged(media / "generated" / ("preview-" + "b" * 32 + ".jpg"), 2)

    plan = await housekeeping.plan_cleanup(session, days=365)  # a year, yet previews still go

    names = sorted(c.path.name for c in plan.previews)
    assert names == sorted([old_photo.name, old_render.name])
    removed, _ = housekeeping.apply_cleanup(plan)
    assert removed >= 2 and not old_photo.exists() and fresh_photo.exists() and fresh_render.exists()


async def test_compose_takes_a_story_from_the_curator(client):
    """The curator's "make a meme / quote card" button is a link into Compose."""
    page = (await client.get("/compose", params={
        "text": "Fed holds rates <b>steady</b>", "link": "https://example.com/story",
        "words": "Fed holds rates steady", "credit": "Reuters", "open": "card"})).text
    assert "Fed holds rates &lt;b&gt;steady&lt;/b&gt;</textarea>" in page
    assert "https://example.com/story</textarea>" in page
    assert '"words": "Fed holds rates steady"' in page and "openQuoteCard(function" in page

    meme = (await client.get("/compose", params={"words": "Rates", "open": "meme"})).text
    assert "{ top: handed.words }" in meme

    # Anything that is not a web address is dropped, and the words are bounded.
    bad = (await client.get("/compose", params={
        "text": "x", "link": "javascript:alert(1)", "words": "</script><script>alert(1)</script>",
        "open": "card"})).text
    assert "javascript:alert" not in bad
    assert "</script><script>alert(1)" not in bad
    plain = (await client.get("/compose")).text
    assert "openQuoteCard(function (files) { if (photoDrop) photoDrop.add(files); }, {\n      text:" not in plain


async def test_a_maker_opened_by_the_curator_sends_its_picture_back_to_the_configured_origin(
    client, monkeypatch
):
    from hub.posting.config import settings

    asked = {"words": "Rates", "open": "meme", "return": "1"}
    off = (await client.get("/compose", params=asked)).text
    assert "const curatorOrigin = \"\";" in off

    monkeypatch.setattr(settings, "curator_origin", "http://127.0.0.1:8001/")
    on = (await client.get("/compose", params=asked)).text
    assert 'const curatorOrigin = "http://127.0.0.1:8001";' in on
    # Only when the curator asked, and never from the address.
    assert 'const curatorOrigin = "";' in (await client.get("/compose")).text
    evil = (await client.get("/compose", params={**asked, "origin": "https://evil.example"})).text
    assert "evil.example" not in evil
