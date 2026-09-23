# Notes for future sessions

Conventions and decisions that are not obvious from reading a single file.
See `README.md` for what the project is and `deploy/DEPLOY.md` for the droplet.

## Environment

```bash
docker compose up -d                              # MySQL 8 on :3307
.venv/bin/python -m pytest                        # 393 tests, real MySQL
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

**Startup hands `processing` rows back to `pending`.** `claim()` commits
`processing` before the first network call, and `rehydrate()` only ever looks
at `pending` -- so a process that dies or restarts mid-send leaves a row no
code path would look at again. For a series head that is worse than one lost
post: the successor is only inserted once a fire completes, so the schedule
stops for good, silently. `reclaim_abandoned()` runs at startup only, behind
the advisory lock below -- the one-worker rule alone was not enough. Do not
call it from the refill, where a post really could be mid-send.

**Only the process holding the MySQL advisory lock reclaims.** `GET_LOCK` is
taken in `_acquire_lock()` on a session kept open for the life of the process,
because the lock lives and dies with that connection -- which is the point: a
scheduler that is SIGKILLed leaves nothing to clean up. `reclaim_abandoned()`
runs only behind it. Without the lock, uvicorn runs the whole lifespan *before*
it binds its socket, so a second instance that cannot even start -- port
already taken -- still reached the reclaim and handed a post the first process
was mid-send back to `pending`, and both sent it. Failing to take the lock is
not fatal: the scheduler runs without reclaiming, which is exactly the
guarantee that held before the reclaim existed. The lock name carries the
database name because `GET_LOCK` names are server-wide, not per-database.

**Shutdown pauses, drains, then shuts down -- in that order.**
`scheduler.shutdown(wait=True)` does *not* wait: `AsyncIOExecutor.shutdown`
ignores the flag ("no way to honor wait=True without converting this method
into a coroutine method") and cancels its pending futures either way, so a
post mid-send is cancelled by a plain `systemctl restart`. `pause()` stops new
posts starting, `_drain()` waits `SHUTDOWN_DRAIN_SECONDS` for the ones already
sending, and only then does the scheduler shut down. Anything still going is
left to `reclaim_abandoned()` at the next startup.

**A skipped series head still materialises its successor.** Only a fire creates
the next occurrence, and a badly overdue head never fires. Without the branch
in `rehydrate()`, a droplet down longer than `MISFIRE_GRACE_HOURS` would end
the series rather than resume it -- the same silent failure by a second route.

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

**A schedule has to fit `scheduled_posts.recurrence`.** The column is
`String(512)` because `MAX_SLOTS` allows 24 times a day, and the longest legal
pattern -- every day of the month plus the last, at 24 times -- encodes to 251
characters. It was `String(100)`, so a 16-slot schedule that `validate()`
approved was rejected by MySQL, as a 500 raised after the settings blob had
already been committed: the page then showed a schedule the scheduler was not
running. Raising `MAX_SLOTS` again means checking `MAX_RECURRENCE_LENGTH` and
widening the column together.

**The Automation page owns exactly one series.** It is marked
`options.automation = True`, and `automation_service` must never touch a
recurring post made by hand on Compose. Re-saving unrelated settings
deliberately does not move the next run -- only a slot change does.

**`platforms` is an options mapping, not a list.** `{"reddit": {"subreddit":
"test"}}`. Reddit needs a per-post target and the spec's schema had nowhere for
it. `normalise_platforms()` still accepts a bare list.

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
  not. Set them from the HTTP status and the platform's own error code, never
  by matching on the exception's text -- `str()` on an atproto
  `RequestErrorBase` is the repr of the whole `Response`, so a substring test
  matches whatever happens to be in a header. Each adapter has a `_classify`
  for this; the two must agree on what a rate limit means, and there is a test
  that says so.
- Anything that can fail per-platform gets a `post_log` row, committed as it
  happens rather than at the end of the run -- `already_succeeded()` is what
  stops a re-attempt double-posting, and rows still in an open transaction do
  not survive the crash that causes the re-attempt. The parent status is
  derived, never set directly to `posted` when something failed.
- An upload is verified as a decodable image before it is kept
  (`app.uploads._verify_image`). `content_type` is a claim by the client, not
  a fact. An unusable author photo is worse than a missing one:
  `select_author_image` orders by `last_used` and the counters only advance
  after a successful post, so a file that will not render stays at the front
  of the queue and every card for that author quietly loses its photo.
- `RenderedCard.author_image_id` says a photo was *selected*;
  `background_used` says it actually rendered. Only the render knows, so the
  Preview button reports `photo_status` of `used` / `unusable` / `none`
  rather than inferring it from the id. A row whose file is missing or corrupt
  keeps its id on purpose -- that is what spends its turn in the rotation and
  moves it to the back.
- A form value that reaches a filename goes through a normaliser first. The
  card `preset` named the cache file as well as the canvas size, and render
  writes with `parents=True`, so `preset="../../x"` walked the PNG out of
  MEDIA_ROOT and returned a url with `..` in it. `normalise_preset()` is the
  only way a preset should be read.
- Anything concatenated into `innerHTML` goes through the `esc()` helper in
  that template. Those strings are built in the browser from JSON, so Jinja's
  autoescaping never sees them -- and quote text is pasted in from anywhere.
  There is a test that reads the templates and checks it.
- Redirects that carry a message go through `app.redirects.see_other`, which
  encodes it. These messages are built from user input, and interpolated raw a
  `#` truncates the message and an `&` splits it into a second parameter.
- `add_header` in Nginx does **not** inherit into a location that sets one of
  its own. `deploy/nginx.conf` repeats the four security headers in every
  location that adds a header; forgetting to silently drops all of them for
  that path, which is how `/media/generated/` was served without `nosniff`.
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

Two traps, both already worked around in `conftest.py`:

- Each test gets its own event loop, and async engine connections are bound to
  the loop that opened them. The engine fixture is function-scoped and the
  schema setup runs in its own `asyncio.run()`.
- `TRUNCATE` and `ALTER TABLE` are DDL in MySQL and force an implicit commit,
  which breaks out of the cleanup transaction. Cleanup uses `DELETE`, so tests
  must not assume specific row ids.

Code under test commits, so assertions that read back state written by another
session need `await session.rollback()` first to drop the read snapshot.

**Pin the clock for any assertion about a sequence of occurrences.** Pass
`after=` to `local_times` / `next_occurrence` rather than reading the real
`now`. Five tests did not, and were failing on their own schedule: "the next
four runs of 09:00 and 12:30" started at 12:30 for three and a half hours a
day, and the ones naming a date were due to fail for good once that date
passed. A sweep with `now` pinned across the clock and into 2030 is how they
were found.

**A tamper in a test has to be a real change.** The session signature is a
160-bit HMAC in 27 base64 characters, so the final character has 2 bits that
decode to nothing and four different characters give identical bytes.
Flipping the last character was a no-op 5.6% of the time, which is exactly
how often that test failed.

## Adding a platform

One module in `services/platforms/` subclassing `PlatformAdapter`, then one
line in `ADAPTERS` in `registry.py`. Secrets map onto the fixed credential
columns via `_SECRET_COLUMNS` — give each secret its own column or the second
will overwrite the first. `_check_secret_columns()` runs at import and raises
if two share one, so that mistake is a startup error rather than a credential
that mysteriously does not work. The Settings form, Compose checkboxes, scheduler and
logging all derive from the adapter class.

## Known gaps

- Video is unbuilt on purpose: Whisper and FFmpeg belong on a local machine,
  not the droplet. `content_builder` returns a clear `ContentUnavailable`.
- Single operator, one password. No multi-user model.
- No pagination on Quotes; it caps at 200 rows.
