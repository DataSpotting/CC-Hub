"""A quote card's alt text describes the picture, never the quote."""

from __future__ import annotations

import pytest
from PIL import Image

from hub.posting.config import settings
from hub.posting.models import AuthorImage, Quote, ScheduledPost
from hub.posting.services import content_builder, image_service
from hub.posting.services.image_service import card_alt_text, colour_tone
from hub.posting.timeutils import utcnow


@pytest.mark.parametrize(
    ("shadow", "highlight", "word"),
    [
        ("#05070f", "#8ab4f8", "blue"),            # the default theme
        ("#0a0a0a", "#f2f2f2", "black and white"),  # the Black & White preset
        ("#2b1d12", "#d9b98a", "brown"),           # Earth tone
        ("#0b2e13", "#7be07b", "green"),
        ("#222222", "#dddddd", "black and white"),
        ("#3a0a0a", "#ff6b6b", "red"),
        ("", "not a colour", "blue"),              # nothing readable: the default
    ],
)
def test_the_tone_is_named_from_the_themes_colours(shadow, highlight, word):
    assert colour_tone(shadow, highlight) == word


def test_the_four_wordings():
    assert card_alt_text("Maya Angelou", None, "blue", True) == (
        "An image of Maya Angelou in blue tones with the provided quote."
    )
    assert card_alt_text("Maya  Angelou", " Jane Doe ", "blue", True) == (
        "An image of Maya Angelou by Jane Doe in blue tones with the provided quote."
    )
    # No photo on the card: never claim one, and no photographer to name.
    assert card_alt_text("Maya Angelou", "Jane Doe", "black and white", False) == (
        "A quote card for Maya Angelou in black and white tones."
    )
    assert card_alt_text(None, None, "blue", False) == "An image with a quote on it, in blue tones."
    assert len(card_alt_text("x" * 3000, None, "blue", True)) == 1000


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "media_root", tmp_path)
    settings.ensure_media_dirs()
    return tmp_path


async def _alt(session, author, media, **image_fields):
    photo = media / "author.jpg"
    Image.new("RGB", (800, 800), (90, 120, 160)).save(photo, "JPEG")
    if image_fields is not None:
        session.add(AuthorImage(author_id=author.id, image_path=str(photo), **image_fields))
    quote = Quote(text="A distinctive sentence nobody else wrote.", author_id=author.id, status="active")
    session.add(quote)
    await session.commit()
    await session.refresh(quote)
    post = ScheduledPost(
        source="manual", content_type="quote_image", quote_id=quote.id, platforms={"bluesky": {}},
        scheduled_time=utcnow(), status="processing", options={"image_preset": "square"},
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    content, _ = await content_builder.build_content(session, post)
    return content.image_alt, quote


async def test_a_cc_by_photo_names_its_photographer(session, author, media):
    alt, quote = await _alt(session, author, media, credit="Jane Doe", license="CC BY-SA 4.0")
    assert alt == f"An image of {author.name} by Jane Doe in blue tones with the provided quote."
    assert quote.text not in alt


@pytest.mark.parametrize("fields", [{}, {"credit": "Jane Doe", "license": "CC0"}])
async def test_a_photo_that_owes_nothing_names_nobody(session, author, media, fields):
    alt, quote = await _alt(session, author, media, **fields)
    assert alt == f"An image of {author.name} in blue tones with the provided quote."
    assert quote.text not in alt


async def test_an_author_with_no_photo_is_not_said_to_have_one(session, author, media):
    quote = Quote(text="Plain gradient only.", author_id=author.id, status="active")
    session.add(quote)
    await session.commit()
    await session.refresh(quote)
    post = ScheduledPost(
        source="manual", content_type="quote_image", quote_id=quote.id, platforms={"bluesky": {}},
        scheduled_time=utcnow(), status="processing", options={"image_preset": "square"},
    )
    session.add(post)
    await session.commit()
    await session.refresh(post)
    content, _ = await content_builder.build_content(session, post)
    assert content.image_alt == f"A quote card for {author.name} in blue tones."
    assert quote.text not in content.image_alt


def test_the_alt_text_helpers_live_with_the_renderer():
    assert image_service.card_alt_text and image_service.colour_tone
