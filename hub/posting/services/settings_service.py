"""Operator-editable configuration.

Before this existed, the quote schedule lived only as a cron string typed into
the Compose form, and the cooldown was the literal 180 repeated in six places.
Both now come from here, so changing them is a form submission rather than a
code edit and a restart.

Deployment facts (database URL, secrets, timezone) stay in ``app.config``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hub.posting.models import AUTHOR_FIELDS, AppSetting
from hub.posting.services.image_service import (
    DEFAULT_PRESET,
    GRADIENT_DIRECTIONS,
    GRADIENT_END_COLOR,
    PHOTO_TINT_HIGHLIGHT,
    PHOTO_TINT_SHADOW,
    PRESETS,
    hex_to_rgb,
    normalise_card_style,
    rgb_to_hex,
)
from hub.posting.services.recurrence import (
    LAST,
    MAX_INTERVAL_DAYS,
    MAX_RECURRENCE_LENGTH,
    WEEKDAY_CODES,
    DayRule,
    EveryDay,
    EveryNDays,
    MonthDays,
    NthWeekday,
    Quarterly,
    Weekdays,
    format_recurrence,
)
from hub.posting.timeutils import to_local, utcnow

logger = logging.getLogger(__name__)

QUOTE_AUTOMATION_KEY = "quote_automation"
CARD_THEME_KEY = "card_theme"
CARD_PRESETS_KEY = "card_theme_presets"
QUOTE_TAGS_KEY = "quote_tags"
MAX_PRESET_NAME = 40

#: The spec's worked example: four quotes a day.
DEFAULT_SLOTS = ["09:00", "12:00", "15:00", "18:00"]
DEFAULT_COOLDOWN_DAYS = 180
MAX_SLOTS = 24

ROTATIONS = ("authors", "pool")
END_KINDS = ("never", "date", "weeks", "posts")
MAX_END_WEEKS = 520
MAX_END_POSTS = 10000

#: Each value selects one branch of ``QuoteAutomation.day_rule``, and one panel
#: of fields in the Automation form.
FREQUENCIES = ("daily", "interval", "weekly", "monthly", "nth", "quarterly")

#: What to tell the operator when a frequency's own fields are incomplete.
_FREQUENCY_PROBLEMS = {
    "interval": (
        f"Repeating every so many days needs a number from 1 to "
        f"{MAX_INTERVAL_DAYS}."
    ),
    "weekly": "Choose at least one day of the week.",
    "monthly": "Choose at least one day of the month.",
    "nth": "Choose which weekday of the month to post on.",
    "quarterly": "Choose the first or last day of the quarter.",
}


@dataclass
class QuoteAutomation:
    """Configuration for the recurring quote poster.

    The schedule is *(which days) x (which times)*: ``frequency`` and the
    fields belonging to it choose the days, ``slots`` chooses the times. Only
    the fields for the selected frequency are read, so switching between them
    does not lose whatever was filled in for the others.
    """

    enabled: bool = False
    slots: list[str] = field(default_factory=lambda: list(DEFAULT_SLOTS))
    cooldown_days: int = DEFAULT_COOLDOWN_DAYS
    content_type: str = "quote_image"
    image_preset: str = "square"
    #: The card's layout and backdrop, as ``image_service.normalise_card_style``
    #: reads it. Colours still follow the Settings theme, and a photo's crop
    #: its own saved position, unless this sets them.
    card_style: dict = field(default_factory=dict)
    #: {"bluesky": {}, "reddit": {"subreddit": "quotes"}}
    platforms: dict[str, dict] = field(default_factory=dict)
    #: Who to draw from: these authors, plus every author in these fields.
    #: Both empty means everyone.
    author_ids: list[int] = field(default_factory=list)
    author_fields: list[str] = field(default_factory=list)
    #: "authors": each chosen author takes a turn in order, so one with 500
    #: quotes does not drown out one with 20. "pool": any quote, as before.
    rotation: str = "authors"
    max_retries: int = 3

    # --- how long it runs ---
    #: ISO date: nothing goes out before it. None is "as soon as it is on".
    starts_on: str | None = None
    #: "never", "date" (until end_date, inclusive), "weeks" (end_weeks after
    #: it started) or "posts" (after end_posts have gone out).
    end_kind: str = "never"
    end_date: str | None = None
    end_weeks: int = 4
    end_posts: int = 30

    # --- which days ---
    frequency: str = "daily"
    #: frequency="interval": every N days, counted from start_date.
    interval_days: int = 3
    #: ISO date. Sticky: it fixes the phase of an interval schedule, so it is
    #: kept across saves rather than reset to today.
    start_date: str | None = None
    #: frequency="weekly": "mon", "thu", ...
    weekdays: list[str] = field(default_factory=lambda: ["mon"])
    #: frequency="monthly": "1".."31", and/or "last".
    month_days: list[str] = field(default_factory=lambda: ["1"])
    #: frequency="nth": "1".."5" or "last", paired with nth_weekday.
    nth: str = "3"
    nth_weekday: str = "mon"
    #: frequency="quarterly": "first" or "last".
    quarter_day: str = "first"

    @property
    def day_rule(self) -> DayRule | None:
        """The day rule this configuration selects, or None if incomplete."""
        if self.frequency == "daily":
            return EveryDay()

        if self.frequency == "interval":
            if not 1 <= self.interval_days <= MAX_INTERVAL_DAYS:
                return None
            return EveryNDays(self.interval_days, self.anchor_date)

        if self.frequency == "weekly":
            days = tuple(
                sorted(
                    WEEKDAY_CODES.index(code)
                    for code in self.weekdays
                    if code in WEEKDAY_CODES
                )
            )
            return Weekdays(days) if days else None

        if self.frequency == "monthly":
            numbers = tuple(
                sorted(
                    {
                        int(d)
                        for d in self.month_days
                        if d.isdigit() and 1 <= int(d) <= 31
                    }
                )
            )
            last = "last" in self.month_days
            return MonthDays(numbers, last) if (numbers or last) else None

        if self.frequency == "nth":
            if self.nth_weekday not in WEEKDAY_CODES:
                return None
            weekday = WEEKDAY_CODES.index(self.nth_weekday)
            if self.nth == "last":
                return NthWeekday(LAST, weekday)
            if self.nth.isdigit() and 1 <= int(self.nth) <= 5:
                return NthWeekday(int(self.nth), weekday)
            return None

        if self.frequency == "quarterly":
            if self.quarter_day not in ("first", "last"):
                return None
            return Quarterly(at_end=self.quarter_day == "last")

        return None

    @property
    def anchor_date(self) -> date:
        """Where an "every N days" schedule counts from.

        Falls back to today so a configuration that predates this field still
        produces a usable schedule rather than none at all.
        """
        for text in (self.start_date, self.starts_on):
            try:
                return date.fromisoformat((text or "").strip())
            except ValueError:
                continue
        return to_local(utcnow()).date()

    @property
    def recurrence(self) -> str:
        """The recurrence string the scheduler understands.

        Empty when the configuration cannot describe a schedule; callers treat
        that as "nothing to run" and ``validate`` explains why.
        """
        rule = self.day_rule
        return format_recurrence(rule, self.slots) if rule else ""

    def validate(self) -> list[str]:
        """Problems with this configuration, as messages for the operator."""
        problems: list[str] = []

        if not self.slots:
            problems.append("Add at least one time slot.")
        elif len(self.slots) > MAX_SLOTS:
            problems.append(f"That is more than {MAX_SLOTS} slots in a day.")

        if self.frequency not in FREQUENCIES:
            problems.append("Unknown repeat frequency.")
        elif self.day_rule is None:
            problems.append(_FREQUENCY_PROBLEMS[self.frequency])
        elif self.slots and not self.recurrence:
            problems.append("One of the time slots is not a valid time.")
        elif len(self.recurrence) > MAX_RECURRENCE_LENGTH:
            # Defence in depth: no combination the form can produce reaches
            # this now that the column is wide enough. It exists so that
            # raising MAX_SLOTS again is caught here rather than by the database.
            problems.append(
                "That schedule is too long to store. Use fewer time slots, or "
                "fewer days of the month."
            )

        if self.cooldown_days < 0:
            problems.append("Cooldown cannot be negative.")
        if self.cooldown_days > 3650:
            problems.append("Cooldown cannot be more than 10 years.")

        if self.content_type not in ("quote", "quote_image"):
            problems.append("Post type must be a text quote or a quote card.")

        if self.image_preset not in PRESETS:
            problems.append("Unknown card shape.")

        try:
            normalise_card_style(self.card_style, strict=True)
        except ValueError as exc:
            problems.append(str(exc))

        if self.enabled and not self.platforms:
            problems.append("Choose at least one platform before turning this on.")

        if self.rotation not in ROTATIONS:
            problems.append("Unknown way of taking turns.")
        unknown = [f for f in self.author_fields if f not in AUTHOR_FIELDS]
        if unknown:
            problems.append(f"Unknown field: {', '.join(unknown)}.")

        problems.extend(self._window_problems())

        for name, options in self.platforms.items():
            if name == "reddit" and not (options or {}).get("subreddit"):
                problems.append("Reddit needs a subreddit to post quotes to.")

        return problems


    def _window_problems(self) -> list[str]:
        problems: list[str] = []
        starts = _parse_date(self.starts_on)
        if self.starts_on and starts is None:
            problems.append("The start date is not a date.")
        if self.end_kind not in END_KINDS:
            problems.append("Unknown way for the schedule to end.")
        elif self.end_kind == "date":
            ends = _parse_date(self.end_date)
            if ends is None:
                problems.append("Choose the date the schedule ends on.")
            elif starts is not None and ends < starts:
                problems.append("The schedule cannot end before it starts.")
            elif self.enabled and ends < to_local(utcnow()).date():
                problems.append("The end date has already passed.")
        elif self.end_kind == "weeks" and not 1 <= self.end_weeks <= MAX_END_WEEKS:
            problems.append(f"Run for 1 to {MAX_END_WEEKS} weeks.")
        elif self.end_kind == "posts" and not 1 <= self.end_posts <= MAX_END_POSTS:
            problems.append(f"Stop after 1 to {MAX_END_POSTS} posts.")
        return problems

    @property
    def starts_on_date(self) -> date | None:
        return _parse_date(self.starts_on)

    @property
    def end_date_value(self) -> date | None:
        return _parse_date(self.end_date)


def _parse_date(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "").strip())
    except ValueError:
        return None


def automation_from_dict(stored: dict | None) -> QuoteAutomation:
    """A schedule's configuration from its stored JSON, healed.

    Unknown keys are ignored rather than raising, so adding a field later does
    not break a database written by an older version; a single ``author_id``
    from before several authors could be chosen becomes a list of one.
    """
    if not stored:
        return QuoteAutomation()
    stored = dict(stored)
    legacy_author = stored.pop("author_id", None)
    allowed = set(QuoteAutomation.__dataclass_fields__)
    config = QuoteAutomation(**{k: v for k, v in stored.items() if k in allowed})
    if legacy_author is not None and not config.author_ids:
        config.author_ids = [legacy_author]
    config.author_ids = sorted({int(a) for a in config.author_ids or [] if str(a).isdigit()})
    config.author_fields = sorted({f for f in config.author_fields or [] if f in AUTHOR_FIELDS})
    if config.rotation not in ROTATIONS:
        config.rotation = "authors"
    if config.end_kind not in END_KINDS:
        config.end_kind = "never"
    config.slots = normalise_slots(config.slots)

    if config.image_preset not in PRESETS:
        # Landscape was dropped when the presets became Instagram-only. A
        # configuration saved before that is not the operator's mistake, so
        # move it quietly rather than making them fix a validation error.
        logger.info(
            "Card shape %r is no longer offered; using %s.",
            config.image_preset,
            DEFAULT_PRESET,
        )
        config.image_preset = DEFAULT_PRESET

    # Loading forgives: a style from an older version, or hand-edited, heals.
    config.card_style = normalise_card_style(
        config.card_style if isinstance(config.card_style, dict) else None
    )
    return config


def automation_to_dict(config: QuoteAutomation) -> dict:
    config.card_style = normalise_card_style(config.card_style)
    return asdict(config)


def normalise_slots(raw: list[str]) -> list[str]:
    """Clean up submitted slots: valid, zero-padded, deduplicated, sorted.

    Sorting matters beyond tidiness -- the scheduler walks slots in order to
    find the next one, and the UI should show them the way they will fire.
    """
    seen: set[tuple[int, int]] = set()

    for value in raw:
        text = (value or "").strip()
        if not text:
            continue
        try:
            hour_text, minute_text = text.split(":", 1)
            hour, minute = int(hour_text), int(minute_text)
        except ValueError:
            logger.warning("Ignoring unparseable time slot %r", text)
            continue
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            seen.add((hour, minute))
        else:
            logger.warning("Ignoring out-of-range time slot %r", text)

    return [f"{hour:02d}:{minute:02d}" for hour, minute in sorted(seen)]


async def _read(session: AsyncSession, key: str) -> dict[str, Any] | None:
    row = (
        await session.execute(select(AppSetting).where(AppSetting.key == key))
    ).scalar_one_or_none()
    return row.value if row else None


async def _write(session: AsyncSession, key: str, value: dict[str, Any]) -> None:
    row = (
        await session.execute(select(AppSetting).where(AppSetting.key == key))
    ).scalar_one_or_none()

    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value

    await session.commit()


async def get_quote_automation(session: AsyncSession) -> QuoteAutomation:
    """The single schedule's configuration from before there were several.

    Only the migration to ``quote_schedules`` and its tests read this now.
    """
    return automation_from_dict(await _read(session, QUOTE_AUTOMATION_KEY))


async def default_cooldown_days(session: AsyncSession) -> int:
    """The first schedule's cooldown, for pages that need a sensible default."""
    from hub.posting.models import QuoteSchedule

    stored = (
        await session.execute(select(QuoteSchedule.config).order_by(QuoteSchedule.id).limit(1))
    ).scalar_one_or_none()
    if not stored:
        return DEFAULT_COOLDOWN_DAYS
    return automation_from_dict(stored).cooldown_days


@dataclass
class CardTheme:
    """The duotone tint quote cards are rendered in.

    Stored as hex, the form a color-picker input speaks, rather than the RGB
    tuples ``image_service`` renders with -- ``shadow_rgb``/``highlight_rgb``
    do that conversion at the one place it is actually needed.
    """

    shadow_hex: str = rgb_to_hex(PHOTO_TINT_SHADOW)
    highlight_hex: str = rgb_to_hex(PHOTO_TINT_HIGHLIGHT)
    #: The backdrop gradient: where it ends, which way it runs, and how far
    #: it travels toward the end colour (0 is a solid highlight colour). The
    #: defaults are the card as it always was.
    end_hex: str = rgb_to_hex(GRADIENT_END_COLOR)
    direction: str = "auto"
    strength: int = 100

    @property
    def shadow_rgb(self) -> tuple[int, int, int]:
        return hex_to_rgb(self.shadow_hex)

    @property
    def highlight_rgb(self) -> tuple[int, int, int]:
        return hex_to_rgb(self.highlight_hex)

    def style_defaults(self) -> dict:
        """The gradient keys of a card style, for a card that does not set its
        own -- ``render_quote_card`` lays a post's style over these."""
        return {"direction": self.direction, "strength": self.strength, "end": self.end_hex}

    def validate(self) -> None:
        """Raise ValueError for a theme the form should refuse."""
        for value in (self.shadow_hex, self.highlight_hex, self.end_hex):
            hex_to_rgb(value)
        if self.direction != "auto" and self.direction not in GRADIENT_DIRECTIONS:
            raise ValueError("Unknown gradient direction.")
        if not 0 <= int(self.strength) <= 100:
            raise ValueError("Gradient strength is a number from 0 to 100.")


async def get_card_theme(session: AsyncSession) -> CardTheme:
    """Current card tint, healing an unparseable stored value rather than
    raising -- the loader forgives old data, saving still rejects bad input.
    """
    stored = await _read(session, CARD_THEME_KEY)
    if not stored:
        return CardTheme()

    allowed = set(CardTheme.__dataclass_fields__)
    theme = CardTheme(**{k: v for k, v in stored.items() if k in allowed})

    defaults = CardTheme()
    if theme.direction != "auto" and theme.direction not in GRADIENT_DIRECTIONS:
        theme.direction = defaults.direction
    try:
        theme.strength = min(max(int(theme.strength), 0), 100)
    except (TypeError, ValueError):
        theme.strength = defaults.strength

    for name in ("shadow_hex", "highlight_hex", "end_hex"):
        try:
            hex_to_rgb(getattr(theme, name))
        except ValueError:
            fallback = getattr(CardTheme(), name)
            logger.warning(
                "Stored card theme %s %r is not a valid hex color; using %s.",
                name,
                getattr(theme, name),
                fallback,
            )
            setattr(theme, name, fallback)

    return theme


async def save_card_theme(session: AsyncSession, theme: CardTheme) -> None:
    await _write(session, CARD_THEME_KEY, asdict(theme))
    logger.info(
        "Card theme saved: shadow=%s highlight=%s end=%s direction=%s strength=%s",
        theme.shadow_hex,
        theme.highlight_hex,
        theme.end_hex,
        theme.direction,
        theme.strength,
    )


# --- Card theme presets -----------------------------------------------------


@dataclass(frozen=True)
class CardPreset:
    name: str
    shadow_hex: str
    highlight_hex: str
    builtin: bool = False


#: Always offered, never stored, so they cannot be deleted or drift. The first
#: is exactly the colours cards rendered in before themes were configurable.
BUILTIN_CARD_PRESETS: tuple[CardPreset, ...] = (
    CardPreset("Blue", rgb_to_hex(PHOTO_TINT_SHADOW), rgb_to_hex(PHOTO_TINT_HIGHLIGHT), True),
    CardPreset("Black & White", "#0a0a0a", "#f2f2f2", True),
    CardPreset("Earth tone", "#2b1d12", "#d9b98a", True),
)


class PresetError(ValueError):
    """A preset the operator submitted cannot be saved; the message says why."""


def _valid_custom(entry: Any) -> CardPreset | None:
    """One stored preset, or None if it is not usable -- a hand-edited row
    must not take the whole Settings page down."""
    if not isinstance(entry, dict):
        return None
    try:
        name = str(entry["name"]).strip()
        shadow = rgb_to_hex(hex_to_rgb(entry["shadow_hex"]))
        highlight = rgb_to_hex(hex_to_rgb(entry["highlight_hex"]))
    except (KeyError, ValueError, TypeError):
        return None
    if not name:
        return None
    return CardPreset(name, shadow, highlight)


async def list_card_presets(session: AsyncSession) -> list[CardPreset]:
    """Built-ins first, then the operator's own in the order they were saved."""
    stored = await _read(session, CARD_PRESETS_KEY) or {}
    custom = [
        preset
        for preset in map(_valid_custom, stored.get("presets", []))
        if preset is not None
    ]
    return [*BUILTIN_CARD_PRESETS, *custom]


async def _write_custom(session: AsyncSession, presets: list[CardPreset]) -> None:
    await _write(
        session,
        CARD_PRESETS_KEY,
        {
            "presets": [
                {"name": p.name, "shadow_hex": p.shadow_hex, "highlight_hex": p.highlight_hex}
                for p in presets
            ]
        },
    )


async def save_card_preset(
    session: AsyncSession, name: str, shadow_hex: str, highlight_hex: str
) -> CardPreset:
    """Save colours under a name, replacing an earlier preset of the same name.

    Raises :class:`PresetError` for a bad name or colour -- saving rejects bad
    input even though loading forgives old data.
    """
    name = " ".join(name.split())
    if not name:
        raise PresetError("Give the preset a name.")
    if len(name) > MAX_PRESET_NAME:
        raise PresetError(f"Preset names are at most {MAX_PRESET_NAME} characters.")
    if name.casefold() in {p.name.casefold() for p in BUILTIN_CARD_PRESETS}:
        raise PresetError(f"{name!r} is a built-in preset; choose another name.")
    try:
        shadow = rgb_to_hex(hex_to_rgb(shadow_hex))
        highlight = rgb_to_hex(hex_to_rgb(highlight_hex))
    except ValueError as exc:
        raise PresetError(str(exc)) from exc

    preset = CardPreset(name, shadow, highlight)
    custom = [p for p in await list_card_presets(session) if not p.builtin]
    for index, existing in enumerate(custom):
        if existing.name.casefold() == name.casefold():
            custom[index] = preset
            break
    else:
        custom.append(preset)

    await _write_custom(session, custom)
    logger.info("Card preset saved: %s", name)
    return preset


async def delete_card_preset(session: AsyncSession, name: str) -> bool:
    """Remove one of the operator's presets. Built-ins are refused."""
    if name.casefold() in {p.name.casefold() for p in BUILTIN_CARD_PRESETS}:
        raise PresetError("Built-in presets cannot be deleted.")
    custom = [p for p in await list_card_presets(session) if not p.builtin]
    kept = [p for p in custom if p.name != name]
    if len(kept) == len(custom):
        return False
    await _write_custom(session, kept)
    logger.info("Card preset deleted: %s", name)
    return True


# --- Quote hashtags ---------------------------------------------------------

DEFAULT_QUOTE_HASHTAGS = ["wordstoliveby", "quote", "qotd"]
MAX_QUOTE_HASHTAGS = 8
MAX_HASHTAG_LENGTH = 30
DEFAULT_THREADS_TOPIC = "Quotes"
MAX_THREADS_TOPIC = 50
#: Threads rejects a topic containing these.
_THREADS_TOPIC_FORBIDDEN = "#.&"


class TagsError(ValueError):
    """The hashtag settings submitted cannot be saved; the message says why."""


@dataclass
class QuoteTags:
    """Hashtags added to the end of quote posts, as many as each platform fits.

    ``hashtags`` are stored without the ``#``. The quote's own label (its
    author's field) is added after them when ``include_label`` is on.
    ``threads_topic`` is what Threads gets instead of tags: it only honours one
    tag per post, which is what its Topic field is.
    """

    enabled: bool = True
    hashtags: list[str] = field(default_factory=lambda: list(DEFAULT_QUOTE_HASHTAGS))
    include_label: bool = True
    threads_topic: str = DEFAULT_THREADS_TOPIC


def parse_hashtag_list(raw: str) -> list[str]:
    """Tags typed into one box: separated by spaces, commas or newlines, ``#``
    optional. Cleaned, de-duplicated (any case) and in the order typed."""
    from hub.posting.services.hashtags import clean_tag

    seen: set[str] = set()
    tags: list[str] = []
    for piece in re.split(r"[\s,]+", raw or ""):
        tag = clean_tag(piece)
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            tags.append(tag)
    return tags


def validate_quote_tags(tags: QuoteTags) -> QuoteTags:
    """Return the settings tidied, or raise :class:`TagsError`.

    Saving rejects bad input; loading (below) only heals old data.
    """
    cleaned = parse_hashtag_list(" ".join(tags.hashtags))
    if len(cleaned) > MAX_QUOTE_HASHTAGS:
        raise TagsError(f"Use at most {MAX_QUOTE_HASHTAGS} hashtags.")
    too_long = [t for t in cleaned if len(t) > MAX_HASHTAG_LENGTH]
    if too_long:
        raise TagsError(
            f"#{too_long[0][:20]}... is over {MAX_HASHTAG_LENGTH} characters."
        )

    topic = " ".join((tags.threads_topic or "").split())
    if len(topic) > MAX_THREADS_TOPIC:
        raise TagsError(f"The Threads topic is over {MAX_THREADS_TOPIC} characters.")
    if any(char in topic for char in _THREADS_TOPIC_FORBIDDEN):
        raise TagsError("A Threads topic cannot contain #, a period or &.")

    return QuoteTags(
        enabled=bool(tags.enabled),
        hashtags=cleaned,
        include_label=bool(tags.include_label),
        threads_topic=topic,
    )


async def get_quote_tags(session: AsyncSession) -> QuoteTags:
    """Current settings, falling back to the defaults for anything unusable."""
    stored = await _read(session, QUOTE_TAGS_KEY)
    if not stored:
        return QuoteTags()

    defaults = QuoteTags()
    raw_tags = stored.get("hashtags")
    tags = (
        parse_hashtag_list(" ".join(str(t) for t in raw_tags))
        if isinstance(raw_tags, list)
        else defaults.hashtags
    )
    topic = stored.get("threads_topic")
    if not isinstance(topic, str) or any(c in topic for c in _THREADS_TOPIC_FORBIDDEN):
        topic = defaults.threads_topic

    return QuoteTags(
        enabled=bool(stored.get("enabled", defaults.enabled)),
        hashtags=tags[:MAX_QUOTE_HASHTAGS],
        include_label=bool(stored.get("include_label", defaults.include_label)),
        threads_topic=topic[:MAX_THREADS_TOPIC],
    )


async def save_quote_tags(session: AsyncSession, tags: QuoteTags) -> QuoteTags:
    tidy = validate_quote_tags(tags)
    await _write(session, QUOTE_TAGS_KEY, asdict(tidy))
    logger.info("Quote hashtags saved: %s", " ".join(tidy.hashtags))
    return tidy
