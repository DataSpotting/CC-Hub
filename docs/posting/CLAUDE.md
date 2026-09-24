# Notes for future sessions

Conventions and decisions that are not obvious from reading a single file.
See `README.md` for what the project is and `deploy/DEPLOY.md` for the droplet.

## Environment

```bash
docker compose up -d                              # MySQL 8 on :3307
.venv/bin/python -m pytest                        # 422 tests, real MySQL
.venv/bin/ruff check app services scripts
scripts/devserver.sh restart                      # start/stop/restart/log
```

`scripts/devserver.sh log 40` tails the dev server. It runs one worker on
purpose — see below.

## Decisions that will look odd without the reason

**The scheduler does not poll.** The spec polled every 60 seconds; this
registers a one-shot job per post instead. If you are tempted to add a "check
for due posts" loop, the thing you actually want is `rehydrate()`, which
already runs at startup and daily at `SCHEDULER_REFILL_HOUR`.

**One uvicorn worker.** The scheduler lives in-process. Four workers means four
schedulers. The claim in `scheduler_service.claim()` makes a double-send
impossible regardless, but the extra copies are pure waste on a 1 GB droplet.

**The APScheduler jobstore is in memory, deliberately.** `scheduled_posts` is
the single source of truth and jobs are rebuilt from it at startup. A
persistent jobstore would be a second source of truth free to drift.

**Claiming is a conditional UPDATE, not `SELECT ... FOR UPDATE SKIP LOCKED`.**
Both prevent a double-fire; the UPDATE takes and releases the row lock in one
statement rather than holding it across the network calls to the platforms.

**Cron is evaluated in `APP_TIMEZONE`, on naive wall-clock time.** croniter
handed an *aware* datetime does absolute-duration arithmetic, so a daily 9am
schedule drifts to 10am over the November fall-back. `_local_wall_clock()`
exists to prevent exactly that; there is a regression test.

**Quote and photo counters advance in `posting_service`, not in the renderer.**
Rendering a card must not consume an author photo's turn, or the Preview button
would silently rotate the pool.

**Recurrences live in `services/recurrence.py`, not the scheduler.** A
recurrence is *(which days) × (which times)*: a `DayRule` says whether a date
qualifies, and a list of slots says when. Three spellings:

- `@slots 09:00,12:30` — every day, the canonical form for a plain daily list
- `@every month on 3rd mon at 09:00` — a day rule plus times
- `0 9 * * *` — cron, for series typed by hand on Compose

`parse_recurrence()` returning None is how a cron is told apart from a pattern;
everything goes through `next_occurrence()`. Patterns exist because cron cannot
express an arbitrary set of times (`0,30 9,12 * * *` is the cross-product), nor
every-N-days, nor `MON#3`, nor `L`.

**Adding a day rule is one class**, not a new search: subclass `DayRule` with
`matches` / `encode` / `describe`, add a branch to `_parse_rule`, and a
`frequency` value in `settings_service`. `_next_pattern_occurrence` walks
forward a day at a time asking `matches`, bounded by `SEARCH_DAYS` -- a linear
scan on purpose, because one correct search beats six chances to get month-end
arithmetic wrong, and it runs once per fire.

**An "every N days" schedule carries its anchor date in the expression.**
Without it the phase is undefined -- which days it lands on would depend on
when the series was created and would shift on every save. `save_automation`
pins `start_date` the first time.

**A skipped head must still continue its series.** A series only advances
when one of its rows *fires*, so `rehydrate()` marking an overdue head
`skipped` used to end it for good -- two hours of downtime silently stopped a
daily schedule forever. The skip branch now materialises the successor first,
then nulls the dead head's `recurrence` (retrying a skipped post fires it, and
a head that kept its recurrence would fork the series). Successor ids go into
`revived` so the stale-job sweep at the end of `rehydrate` does not cancel the
job just registered for them.

**`automation_service.reconcile()` runs at startup**, from the lifespan in
`app/main.py` and deliberately *after* `scheduler_service.start()`. It repairs
the case where `app_settings` says the schedule is on but no live series
exists -- otherwise the page shows "Off" with no way back except re-saving the
form. It must not live in `SchedulerService.start()`: `automation_service`
imports `scheduler_service`, so that would be an import cycle.

**Cancelling the managed head turns the whole schedule off.** `cancel_post`
flips `config.enabled` for the automation-flagged row. Cancelling only the row
would leave the configuration saying enabled, and reconcile would then start
it again on the next restart.

**The Automation page owns exactly one series.** It is marked
`options.automation = True`, and `automation_service` must never touch a
recurring post made by hand on Compose. Re-saving unrelated settings
deliberately does not move the next run -- only a slot change does.

**`platforms` is an options mapping, not a list.** `{"reddit": {"subreddit":
"test"}}`. Reddit needs a per-post target and the spec's schema had nowhere for
it. `normalise_platforms()` still accepts a bare list.

**The card font is vendored, not taken from the host.** Every entry in
`FONT_CANDIDATES_*` used to be a Linux or macOS path, so on Windows the lookup
failed and Pillow's built-in face was used -- at `load_default()`'s default
size 10, on a 1080px canvas, with no em-dash and no accented letters. The
vendored DejaVu Serif in `static/fonts` is tried first, and `_font_at()`
always passes a size so a future gap degrades to small-but-readable rather
than illegible. The tests measure the rendered ink, because the old ones
checked dimensions and non-blankness and passed throughout.

**Card text is placed where the photo is quiet.** `_calmest_band()` scores
candidate positions on edge energy and luminance spread and takes the lowest,
with a gentle pull toward the centre so a flat background still centres.
Centring unconditionally put the quote across the subject's face. The scrim
follows the text rather than always darkening the middle. Pillow only --
numpy is not a dependency and this does not justify making it one.

**Presets are Instagram's two shapes only**, square 1080 and portrait
1080x1350. A stored `landscape` heals to square when the config loads
(`get_quote_automation`), but `validate()` still rejects an unknown shape
submitted through the form: the loader forgives old data, not bad input.

**Quote selection is length-aware.** `select_quote(max_chars=...)` filters on
the length of the *posted* form -- text plus the wrapper and the author's name
-- because that is what the platform measures. `registry.tightest_text_limit`
gives the cap from the platforms a post targets. Without it the rotation hands
a 700-character quote to Bluesky and the adapter rejects it at send time.

**`AUTHOR_FIELDS` is a fixed tuple in `app/models.py`, not an ENUM.** Fixed
because free text means "draw from Self-Help" silently missing a typo'd
"Self Help"; not an ENUM because adding a category should not need a
migration. Importers only accept a value already in the tuple.

**Generated cards are public; uploads and author photos are not.** Instagram's
publishing API fetches media from a URL rather than accepting bytes, so
`/media/generated/` has to be reachable without a cookie. Nginx serves it
directly in production.

## House style

- All datetimes in the database are naive UTC. Cross into local time only
  through `app/timeutils.py`.
- Adapters raise `PlatformError` with `retryable` / `rate_limited` /
  `invalid_content` set. The retry logic reads those flags; getting them wrong
  means a permanent failure gets retried three times, or a transient one does
  not.
- Anything that can fail per-platform gets a `post_log` row. The parent status
  is derived, never set directly to `posted` when something failed.
- Jinja: do not name a template context key `values`, `items` or `keys` —
  Jinja resolves `obj.values` to the dict method before the key. That cost a
  500 once.
- Show/hide in templates is `el.hidden = …`, which works only because
  `app.css` carries `[hidden] { display: none !important }`. The UA rule is
  plain `display: none`, so anything with a display of its own — `.field-row`
  is flex — ignores the attribute and stays on screen. Do not remove it.
- Comments explain *why*. The code already says what.

## Testing

Tests use a real MySQL (`social_media_posting_test`, created and dropped per
run), not SQLite: `RAND()`, native `ENUM`/`JSON`, and the `UPDATE`-based claim
are not faithfully emulated.

Three traps, all already worked around in `conftest.py`:

- Each test gets its own event loop, and async engine connections are bound to
  the loop that opened them. The engine fixture is function-scoped and the
  schema setup runs in its own `asyncio.run()`.
- `TRUNCATE` and `ALTER TABLE` are DDL in MySQL and force an implicit commit,
  which breaks out of the cleanup transaction. Cleanup uses `DELETE`, so tests
  must not assume specific row ids.
- A module that opens its own session (`from app.database import SessionLocal`)
  binds the symbol at import, so `bind_app_sessionmaker` in `conftest.py` has
  to patch it on that module by name. Add new ones there or they will talk to
  the development database.

Reading an attribute of an object that was expired by `await session.rollback()`
triggers a lazy reload, which cannot run from a sync context — capture ids
before the rollback.

**A test that previews from *now* must not assert an order.**
`preview_occurrences()` starts at the current time, so which slot comes first
depends on when the suite runs. Four tests asserted a fixed order and failed
between 11% and 46% of the day; they passed in CI and on the machine they were
written on, and blew up on a fresh clone at lunchtime. Assert the set and the
alternation, or pin the clock by passing `after=` to `next_occurrence()`. Never
hardcode a future date either — it expires.

Code under test commits, so assertions that read back state written by another
session need `await session.rollback()` first to drop the read snapshot.

## Adding a platform

One module in `services/platforms/` subclassing `PlatformAdapter`, then one
line in `ADAPTERS` in `registry.py`. Secrets map onto the fixed credential
columns via `_SECRET_COLUMNS` — give each secret its own column or the second
will overwrite the first. `_check_secret_columns()` enforces that at import,
so a missing or doubled mapping fails at startup rather than silently storing
one working credential and losing the other. The Settings form, Compose checkboxes, scheduler and
logging all derive from the adapter class.

## Known gaps

- Video is unbuilt on purpose: Whisper and FFmpeg belong on a local machine,
  not the droplet. `content_builder` returns a clear `ContentUnavailable`.
- Single operator, one password. No multi-user model.
- No pagination on Quotes; it caps at 200 rows.
