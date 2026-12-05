# Notes for future sessions

Conventions and decisions that are not obvious from reading a single file.
See `README.md` for what the project is, `deploy/DEPLOY.md` for the server and
`deploy/docker/README.md` for its containers.

"The droplet" in these notes, and in the curator's code (`DROPLET_URL`,
`droplet.py`), is the server the app runs on. It was a 1 GB DigitalOcean droplet;
it is now the operator's home server, in Docker behind a Cloudflare Tunnel. The
1 GB and one-CPU figures in the reasons below are the droplet's, kept as the
reasons were given -- the home server has more room, but one process and a
light footprint are still the design.

## Environment

```bash
docker compose up -d                              # MySQL 8 on :3307
.venv/bin/python -m pytest                        # ~990 tests, real MySQL
.venv/bin/ruff check app services scripts
scripts/devserver.sh restart                      # start/stop/restart/log
```

`scripts/devserver.sh log 40` tails the dev server. It runs one worker on
purpose — see below.

## Deployment (Docker)

Production is `deploy/docker/compose.yaml`: `mysql`, `app`, `nginx`, `cloudflared`
(names fixed: the operator's backup and the curator address them). The old
droplet files are in `deploy/archive/droplet/`, for the record only.

**Nothing is published on the host, and the tunnel is the only way in.**
cloudflared dials out to Cloudflare and hands requests to nginx on 8081 over the
internal `tunnel` network. `db` (named `posting-db`, for the metrics stack), `web`, `tunnel` and `posting-api` are internal (no
route out); the app alone is on `egress`, for the platforms' APIs. cloudflared has
its own `cloudflared-egress` rather than sharing `egress`: every container on a
network can reach every other, so sharing it would let cloudflared reach the app's
8080 directly and skip nginx -- its limits, headers and body cap.

**Each container runs read-only, as a fixed non-root uid, with `cap_drop: ALL`
and nothing added back** (none was needed: mysql 999, app 10001, nginx 101,
cloudflared 65532; the host directories are chowned to those, so changing a uid
means re-chowning). The app writes only under `MEDIA_ROOT` (`/data/media`, a
volume) and `/tmp`, a tmpfs where python-multipart spools uploads over 1 MB.
Bytecode is compiled into the image and `PYTHONDONTWRITEBYTECODE` is set, since
nothing can cache it later. A new feature that writes anywhere else fails with
EROFS in production while passing every test -- put it under `MEDIA_ROOT`. mysql
runs as its own uid so its entrypoint needs no root to chown or step down. nginx
bypasses its image's entrypoint scripts, which rewrite files under `/etc/nginx`.

**Two proxies, each trusted only from one place.** nginx takes the visitor's
address from `CF-Connecting-IP` only from the tunnel subnet (`set_real_ip_from`,
which must match `compose.yaml`'s `tunnel` subnet), and sends the app
`X-Forwarded-For: $remote_addr` -- that one address, whatever the client sent.
uvicorn believes `X-Forwarded-For` only from nginx's fixed address on `web`
(`FORWARDED_ALLOW_IPS`, one YAML anchor with the `ipv4_address`). Without the
first, every visitor would arrive as cloudflared and the login limits would lock
everyone out together; without the second, anyone on `posting-api` could name
their own address. The app has a fixed address too, because nginx resolves
`app` once at start and a recreated container would otherwise move away from it.
The cost: `docker compose run app ...` asks for the same address, so it fails with
"Address already in use" while the app runs -- stop the app first (the Updating steps do).

**`proxy_set_header` follows the `add_header` rule**: a location with any of its
own inherits none of the server's. `deploy/docker/nginx.conf` sets them all at
server level and no location sets one; `/static/` is proxied to the app (its files
are in the image) with `expires 7d`, which is not `add_header` and so keeps the
four security headers. nginx mounts only `media/generated`, read-only, so no
config mistake can serve an upload.

**Both env files are read literally (`format: raw`).** Compose's default env-file
format expands `$NAME`, so the Argon2 hash (`$argon2id$v=19$...`) lost its `$`
parts and no password logged in, and a `$` in a password changed silently;
quoting fixed one value at a time and broke the old `.env` copied for the restore
test. Raw means every character is taken as written, quotes and trailing spaces
included -- so `Settings._unquote_hash` strips a pair of quotes from the hash (it
never contains any), and `admin_hash_problem()` stops startup for a hash that does
not start `$argon2`, which otherwise fails every login as a wrong password. A test
checks every `env_file` in both compose files says `format: raw`.

**The database password can stand apart from the URL** (`DATABASE_PASSWORD`,
applied in `Settings._apply_database_password` with SQLAlchemy's own escaping). In
`DATABASE_URL` an `@` ends the password and a `%` starts an escape. Because the
rendered URL can then carry `%40`, `migrations/env.py` doubles `%` for alembic's
ConfigParser, which reads `%` as interpolation.

**The MySQL passwords cannot contain `'` or `\`**, and `compose.yaml` wraps the
mysql entrypoint to refuse them. The image's `docker-entrypoint.sh` pastes
`MYSQL_ROOT_PASSWORD` and `MYSQL_PASSWORD` into SQL between single quotes,
unescaped: a `'` failed the setup, the restart skipped it (the data directory
existed), and MySQL came up healthy with root's password still empty; a `\` is
read as an escape, so the stored password differed from the file's. `$` in that
wrapper is `$$` because the compose file itself is interpolated.

**`stop_grace_period: 30s`.** The scheduler drains mid-send posts for up to
`SHUTDOWN_DRAIN_SECONDS` (20) on SIGTERM; Docker's default of 10 seconds would kill
them first -- the same reason the systemd unit had `TimeoutStopSec=30`.

**`posting-api` is created by this stack, named without the project prefix**, so
the curator's compose can join it as `external`. The app is `posting-app` there.
The curator reaches the app directly, not through nginx; its requests are not
trusted for `X-Forwarded-For`, and `/api/curator/*` needs its token as ever.

**The restore test (`compose.restore-test.yaml`) gives the app no route out.** A
restored backup holds live tokens and posts that are due. nginx alone gets a
non-internal network (`front`), only because Docker publishes no port for a
container whose networks are all internal; it is published on 127.0.0.1. The file
forces `PUBLIC_BASE_URL=http://localhost:8081` -- an `https://` one marks the
login cookie Secure and a browser never sends it back over http -- and `DRY_RUN`.

**Images are pinned by tag and digest** (the digest of the multi-arch index, so it
works on any architecture). Moving one is a deliberate change, like `GRAPH_VERSION`.

**The operator's time zone is Central, `America/Chicago` (CST/CDT).** The curator and the
metrics app use it; this app's code default is still `America/New_York` (kept so the tests
and old installs do not change under anyone), so set `APP_TIMEZONE=America/Chicago` in
`app.env`. Cron and the quote schedules are evaluated in `APP_TIMEZONE` on wall-clock time,
so changing it moves every "9am" series by the difference (one hour) -- stored one-off times
are UTC and do not move. Not a fixed UTC-6, which would be wrong for half the year.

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

**The lock session sets its own `wait_timeout`, and the hold is re-checked.**
That connection takes the lock and then sits idle for the life of the process,
which is exactly what `wait_timeout` kills -- 8 hours by default and lower on
plenty of hosts. Timed out, the lock is released with nothing to say so, and
the reclaim guard is off while still looking on. `LOCK_SESSION_TIMEOUT_SECONDS`
raises the timeout on that one session, and because no timeout is a guarantee
-- a MySQL restart or an admin's `KILL` drop it too -- `_refill_job()` calls
`_verify_lock()` and re-takes it. The re-take is deliberately *not* conditioned
on already holding a session: `_verify_lock()` discards the one it just found
dead, and a startup that lost the race never had one, so `None` is precisely
the state with something to retake.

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
exists to prevent exactly that; there is a regression test. The other half:
`next_occurrence` never answers a time at or before `after`. In the hour the
clocks go back, 01:30 is still ahead on the wall clock at 01:12 the second time
round, but its UTC is the *first* 01:30 -- an hour gone. `register()` fires a
past time at once, the fire computed the same past time again, and the series
reposted in a loop until 02:00. A slot in the repeated hour fires once.

**The refill looks at least 26 hours ahead** (`MIN_HORIZON_HOURS`), whatever
`SCHEDULER_HORIZON_HOURS` says. Refills are a day apart in local time, which is 25
hours on the night the clocks go back; a 24-hour horizon left that last hour
unregistered (the stale-job sweep even removed jobs Compose had made) to fire late.

**Every send goes through `SchedulerService.run_claimed`** -- the scheduler's
`_fire`, Compose's "post now", Retry and "Post one now". It registers a retry's
job, moves a series on only once its head is *finished* (never while a retry is
still to come), and on an unexpected exception rolls back, marks the post failed
and still moves the series on. Post-now and Retry used to call `execute_post`
themselves: a retry was left `pending` with no job, so the next refill found it
hours overdue and skipped it, and post-now on a repeating post made its successor
before its own retry -- which then made a second one.

**A series row is marked once it has handed on** (`options.series_handed_on`,
`SERIES_HANDED_ON`). `materialise_next` makes nothing for a marked row, and the
mark is set after the successor copied the options, so it stays on that row.
Retry marks a series row before re-sending it: a row sent again is a one-off,
and its retry or skip would otherwise fork the series. For a schedule's row,
`materialise_next` also makes nothing when the schedule already has a pending
head: saving on the Automation page while the head was mid-send could not see
the `processing` row and made a new head, and the send then made a second.

**Only a pending post can be cancelled**, under `SELECT ... FOR UPDATE` like an
edit. Cancelling one mid-send deleted the photos Meta was about to fetch, and
the send's own result then overwrote `cancelled` anyway. A schedule's head is
the exception: cancelling it turns the schedule off, which is safe mid-send.

**Quote and photo counters advance in `posting_service`, not in the renderer.**
Rendering a card must not consume an author photo's turn, or the Preview button
would silently rotate the pool.

**Sends are serialised, and each one starts a new transaction first.** A quote
is chosen by `last_posted`, which the send only writes once a platform has
accepted the post, so two sends that overlap both read the pool as unused and
pick the same quote. They do overlap: `register()` gives every overdue post the
same run time, so a droplet that was down fires its whole backlog inside one
second. `_send_lock()` orders them -- but that alone fixed nothing, and this is
the part worth remembering: InnoDB is REPEATABLE READ, so a session's first
read fixes a view it keeps for the rest of its transaction. `_fire` loads its
post *before* it waits for the lock, so by the time it runs, its view is older
than the `last_posted` the previous send just committed. `execute_post` commits
once inside the lock to drop it. `commit()` and not `rollback()`: both end the
transaction, but `rollback()` expires every loaded instance and the next read
of `post.retry_count` would be a lazy load with no greenlet to run it in.

Two sends of the same quote is what this prevents; a lost `times_posted`
increment is the other half. **The counters advance once per post, not per
attempt:** only the attempt on which the first platform took it applies the side
effects, and a `quote_image` retry redraws the card with the author photo the
history row says already went out (`_photo_already_sent`) -- the rotation has
moved on by then, and the platforms that missed it would get a different card.
A lost increment is why the counters are `UPDATE ... SET
times_posted = times_posted + 1` rather than read-modify-write in Python.

**The send lock is one lock per event loop**, not one module-level lock.
`asyncio.Lock` binds itself to the first loop that has to *wait* on it and
raises on every other one -- uncontended acquires never touch a loop, so a
single shared lock works right up until it is contended twice under different
loops. The app runs one loop for the life of the process, so this resolves to
one lock there; each test gets its own loop, so it would not.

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
`resumed_ids` so the stale-job sweep at the end of `rehydrate` does not cancel the
job just registered for them.

**`automation_service.reconcile()` runs at startup**, from the lifespan in
`app/main.py` and deliberately *after* `scheduler_service.start()`. For every
schedule it repairs the case where the schedule says it is on but no live series
exists -- otherwise the page shows it running with nothing scheduled -- and
finishes one whose end passed while the app was down. It must not live in
`SchedulerService.start()`: `automation_service` imports `scheduler_service`, so
that would be an import cycle (the scheduler reaches back only through a lazy
import in `materialise_next`).

**Cancelling a schedule's head turns that schedule off.** `cancel_post` and the
Stop button (`/api/recurring/<id>/stop`) call `turn_off` for a row with a
`schedule_id`. Cancelling only the row would leave the schedule saying it is on,
and reconcile would then start it again on the next restart.

**A schedule has to fit `scheduled_posts.recurrence`.** The column is
`String(512)` because `MAX_SLOTS` allows 24 times a day, and the longest legal
pattern -- every day of the month plus the last, at 24 times -- encodes to 251
characters. It was `String(100)`, so a 16-slot schedule that `validate()`
approved was rejected by MySQL, as a 500 raised after the settings blob had
already been committed: the page then showed a schedule the scheduler was not
running. Raising `MAX_SLOTS` again means checking `MAX_RECURRENCE_LENGTH` and
widening the column together.

**The Automation page runs several schedules, each owning one series**
(`quote_schedules`, `services/automation_service.py`). What a schedule posts and
when is a `QuoteAutomation` stored as JSON in `config` (read only through
`config_of` / `automation_from_dict`, which heal old data: a single `author_id`
becomes `author_ids`), so a new option needs no migration; `enabled`,
`posts_sent`, `started_at`, `ended_at` and `end_note` are columns because they are
counted and queried. Its series rows carry `scheduled_posts.schedule_id` (SET NULL,
so deleting a schedule keeps its history) *and* `options.automation = True`, which
the rest of the app reads as "owned by the Automation page": not draggable on the
calendar, not editable on the Scheduled page. `automation_service` must never touch
a recurring post made by hand on Compose (no `schedule_id`). Re-saving unrelated
settings deliberately does not move the next run -- only a slot change does, or a
start/end change that rules the current run out. The single schedule from before
(app_settings `quote_automation`) became schedule 1 in the migration, with its live
head and history pointed at it; `get_quote_automation` remains only to read that
blob.

**How long a schedule runs is decided by `next_run`, in one place.** It applies the
start day (local midnight), the end (`date` is inclusive, so the local midnight
after it; `weeks` count from `started_at` or the start day, whichever is later;
`posts` compare `posts_sent`) on top of `next_occurrence`. The scheduler's
`materialise_next` asks `continue_series` instead of `next_occurrence` for a row with
a `schedule_id`: it counts the post (`sent` -- a skip is not a post; an atomic
`UPDATE`), and when nothing is left it calls `finish`, which turns the schedule off
and writes `end_note` for the page and the dashboard. Turning a schedule on from off
(`save`) starts a new run: `posts_sent`, `started_at` and the note reset. The
calendar projects a schedule's series with the same `next_run`, so it stops where
the posts stop. "Post one now" is a one-off row with the schedule's id and no
recurrence: a real post, not counted, and the series is left alone.

**Several authors take equal turns** (`quote_service.select_quote(rotation=
"authors")`, the default; `"pool"` is the old any-quote behaviour). A schedule draws
from `author_ids` plus every author in `author_fields` (`QuotePool`; both empty is
everyone). With turns, the author whose most recent post is oldest -- among those
with a quote that could go out now -- is picked first (`_next_author`, ties shuffled),
and only then one of their quotes by the usual rule, so an author with 500 quotes
does not crowd out one with 20. It reads `quotes.last_posted`, so turns are shared
across schedules and need no state of their own; a preview, which posts nothing,
passes `recent_authors` instead.

**Schedules that share a platform are never closer than `MIN_GAP_MINUTES`**
(`services/schedule_clash.py`, the operator's "prevent clashing entirely"). Checked
when a schedule is saved on or switched on, never at fire time (by then the only
choices are late or not at all): both are walked with `next_run` over
`HORIZON_DAYS`, start and end included, capped at `MAX_RUNS` (a dense schedule
repeats daily, so the cap loses nothing). A schedule that is off may be saved
clashing; it just cannot be turned on. A failed save re-renders the form with what
was typed (400) rather than redirecting it away.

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

**The card is one gradient, not a frame around separate pieces.** Two earlier
designs are gone: a cream print-frame around a photo band + dark panel (the
panel grew with the text, the photo shrank), and before that a top/bottom
split. Both are deleted, not just superseded, because the underlying
approach was wrong, not just the proportions: `_gradient()` fills the *whole*
canvas first (a blue duotone, left highlight to right dark), and the photo
is composited on top of it, cover-cropped to fill its left-half box exactly.
The text box is fixed by the layout regardless of photo size or presence --
nothing here grows or shrinks the photo's box based on the quote; only the
font size adapts, same shrink-to-fit loop as always.
Text sits over the gradient's dark side, never over the photo, so there is
nothing to dim or hunt for a quiet spot on. Pillow only -- numpy is not a
dependency and this does not justify making it one.

**The photo is feathered into the gradient, not pasted as a hard rectangle.**
A version that fit the whole photo inside its box without cropping
(`_contain_fit`, since deleted) was tried first, specifically to avoid
cutting off part of a portrait photo -- but with no crop, a photo whose
aspect ratio does not match the box leaves flat gradient showing on some
sides and not others, which reads as a background behind a sticker, not a
fade. `_feathered_mask()` softens that: the photo is cover-cropped to fill
its box exactly (same OOM reasoning as the old `_cover_crop` this restores --
crop from the source's own resolution first, never scale up to cover, so a
lopsided source can never demand an oversized intermediate), then composited
through an alpha mask that is opaque in the middle and fades to transparent
over `PHOTO_FEATHER_RATIO` of its shorter side at every edge -- so it
dissolves into the gradient underneath instead of ending in a hard line.
Cropping a portrait photo's face is an accepted tradeoff of this design,
not an oversight -- pick photos whose framing already suits a tall box.
The fitted photo is run through `ImageOps.colorize()` against
`PHOTO_TINT_SHADOW`/`PHOTO_TINT_HIGHLIGHT` -- not `.convert("L")` back to
RGB -- so every author's photo, whatever its original colours, reads as the
same blue duotone matching the operator's own site, rather than true grey.

**The tint is operator-configurable, stored as hex.**
`PHOTO_TINT_SHADOW`/`PHOTO_TINT_HIGHLIGHT` are still the defaults, but
`render_card_sync` now takes `tint_shadow`/`tint_highlight` as parameters --
every existing caller that omits them gets the exact old behaviour, since
the defaults *are* the module constants. `settings_service.CardTheme` stores
the two colours as `#rrggbb` strings (the form a color-picker input speaks)
and exposes `shadow_rgb`/`highlight_rgb` for the one place that actually
needs tuples. `image_service.hex_to_rgb`/`rgb_to_hex` do the conversion and
are the only parser -- Settings validates through the same function before
saving, so a bad value is a rejected form, not a healed one; a value already
in the database that fails to parse (hand-edited, or from a future version)
falls back to the default instead of crashing the render. `_cache_key()`
now folds the two hex strings in too, or changing the theme would keep
serving the old cached JPEG for every quote already rendered once.

**A card's layout is a style dict, read only through `normalise_card_style`.**
Six layouts: four splits (`split_left` is the original card, `split_right`,
`split_top`, `split_bottom`), `overlay` (photo fills the card) and `whole` (the
entire photo, uncropped, feathered only where it meets the gradient). The
last two place the words on a 5x5 grid (`text_cell` "row,col"; the outer
rows and columns push the block to the margin, the rest centre it on the
cell); `"auto"` falls back to `position`, which reproduces the old overlay
exactly. One renderer, `render_card_sync(style=...)`, draws all of them for
database quotes, custom cards and the Automation schedule alike --
`style=None` is byte-identical to the card before styles existed, and a
style equal to the default is left out of `_cache_key` and the history row so
old cached cards stay valid. `focus_*`, `direction`, `strength` and `end` may
be None, meaning inherit: `render_quote_card` lays a post's style over the
Settings theme's gradient (`CardTheme.style_defaults()`) and over the photo's
own saved crop (`author_images.focus_x/y`). The crop is per photo because a
scheduled card draws from the author's whole pool. A custom card resolves
every inherited value at Compose time, like its colours. The negative is
applied to the photo *before* the duotone, so a duotone card stays in the
theme's two colours; the gradient and the words are never inverted. The old
stored layout name `split` reads as `split_left`. `app/card_form.py` is the
one reader of the style form fields (`templates/_card_style.html`).

**The Settings page previews the theme by rendering a real card, not a CSS
swatch.** `/api/settings/card-theme/preview` takes the colours currently
typed into the form -- unsaved -- and renders one sample card through the
exact same `render_card_sync` a real post uses, overwriting a fixed
`theme-preview.jpg` each time rather than one keyed by the colours: it is a
scratch preview nobody else needs to see, so there is nothing to prune.

**Cards render as JPEG, not PNG.** Instagram's Content Publishing API only
accepts JPEG, and every other platform is happy with it too, so there is one
output format rather than a per-platform branch. `_cache_key()` and
`prune_generated()`'s glob both look for `.jpg`; changing the format back
means changing both.

**Presets are Instagram's two shapes only**, square 1080 and portrait
1080x1350. A stored `landscape` heals to square when the config loads
(`get_quote_automation`), but `validate()` still rejects an unknown shape
submitted through the form: the loader forgives old data, not bad input.

**Quote selection is length-aware.** `select_quote(max_chars=...)` filters on
the length of the *posted* form -- text plus the wrapper and the author's name
-- because that is what the platform measures. `registry.text_caps`
gives the caps from the platforms a post targets: `max_chars`, and `max_bytes` for a
platform with `counts_bytes` (Threads, which counts UTF-8 bytes -- the curly quotes
and em-dash of the wrapper are three each, `QUOTE_WRAPPER_BYTES`). Without it the
rotation hands a 700-character quote to Bluesky and the adapter rejects it at send
time; without the bytes, a quote that fit 500 characters but not 500 bytes was refused
by Threads and, never marked used, picked again at every fire.

**A photo on any post type is sent from a public copy.** `custom_text`,
`news_link` and plain `quote` posts used to send the raw upload path, which
Instagram and Threads refused: they fetch by URL and uploads are private.
`_attached_public_copies` makes the same `generated/post-<id>[-n].jpg` an
image post uses. Unlike an image post, a missing or unreadable attachment is
logged and left out rather than failing the post.

**A plain `quote` post can carry an uploaded photo; `quote_image` cannot.**
`_build_quote_content` only pulled `image_paths` from the rendered card, so
Compose's own upload field -- already wired for `custom_text`/`news_link` --
silently did nothing for a quote post, because the images input was hidden
by `data-when-type` whenever `content_type` was `quote` in the first place.
`quote_image` still ignores an attached photo: it always has a generated
card, and there is nowhere on a duotone gradient card for a second image to
go.

**An `image` post sends normalised JPEG copies, not the uploads.** Instagram and
Threads fetch by URL and `public_url_for()` only accepts files under
`generated/`, while uploads are private on purpose -- so `content_builder` makes
`generated/post-<id>.jpg` (EXIF rotation applied, transparency flattened onto
white, long side capped) -- and `post-<id>-2.jpg`, `-3` ... for further photos --
and every platform is sent those files. The names are fixed per post and position
so a retry reuses them and so they can be found again to delete (built by name,
never globbed, so `post-1` cannot match `post-12`).
**They are deleted a minute after the post, not at once.** `_finish` queues
`scheduler_service.schedule_media_cleanup` (`POST_MEDIA_DELETE_DELAY_SECONDS`,
60) -- slack for a Meta fetch that lands after the publish call returned --
and `clear_post_media` then removes the files and the row's `image_paths` /
`generated_image_path`, so nothing points at a file that is gone. The job is
in memory like every other, so `sweep_posted_media` at startup catches one a
restart lost; it skips posts younger than the delay, so a second process
starting cannot cut another's minute short. A recurring post keeps its
uploads (the next occurrence sends them) and loses only its own copies.
The Instagram aspect-ratio crop (4:5 to 1.91:1) lives in `InstagramAdapter.post`
and writes `post-<id>[-n]-ig.jpg`, because no other platform has that rule and they
should get the whole photo. Files are removed by `_finish` only when the post is
`posted` (a minute later, see above) -- never on `partial`/`failed`, where a
retry needs them -- and when a pending post is cancelled. An image post cannot recur, since its photos are gone
after the first send.

**A post with more images than a platform takes is trimmed, not failed.**
`PlatformAdapter.max_images` (Bluesky and Mastodon 4, Facebook and Instagram 10,
Threads 20, Reddit 1) is applied in `posting_service._fit_images` to a *copy* of
the content, so the other platforms still get the full list; the success log row's
`response_json` gets `"images_sent": "4 of 6 images"`. The adapters' own
`validate()` refusals stay as a backstop. Instagram and Threads post more than one
image as a carousel (a child container per image, each polled, then a parent that
names them). Both carousel flows follow Meta's documentation but have only run
against `httpx.MockTransport` -- verify on a real account, like the rest of Meta. Failed posts that are never retried or cancelled leave their
upload behind; `scripts/cleanup.py` (`services/housekeeping.py`) prunes those by
age, but never a file that a `pending` or `processing` post still refers to, and
failed/partial posts only past the age cutoff because `/retry` can revive them.

**Quote hashtags are fitted per platform at send time, not baked into the text.**
`PostContent.text` is shared, but limits are not (Bluesky 300 graphemes, Threads
500 UTF-8 bytes, Instagram 2200), so `build_content` puts the candidates in
`PostContent.hashtags` and `posting_service._fit_tags` builds each platform's copy
with `services.hashtags.fit_hashtags` and that adapter's own `text_length`. Tags go
in priority order and the first that does not fit ends the line -- never "#qotd but
not #quote" -- and not even the blank line is added when none fit. The last tag is
the quote's label (`label_hashtag(author.field)`). A tag is `\w+` -- Unicode letters, so `#Café`
stays whole (ASCII-only made it `#Caf`). `uses_hashtags = False` on
Reddit (no hashtags) and Threads, which honours one tag per post: it gets
`PostContent.topic` in its `topic_tag` option instead, only when Compose left that
blank. The list, the label switch and the Threads topic are `QuoteTags` in
`app_settings` (Settings page); saving rejects bad input, loading heals. Quote
posts take their tags from there; news posts from the curator bring their own
(`options.hashtags` / `options.topic`, describing the kind of story). `custom_text`
and `image` posts carry none.
`DryRunAdapter` delegates `text_length` so a dry run fits the same tags.

**A thread is a `custom_text` post carrying `options.thread`, not a content type.**
`{"parts": [...], "numbered": bool}`, read only through
`content_builder.thread_options` (fewer than two parts is no thread); `custom_text`
holds the parts joined, which is what a platform without threads gets (Facebook,
Instagram, Reddit) and what lists show. No ENUM change, so no migration. Where
`supports_threads` (Bluesky, Mastodon, Threads), `shape_for_platform` turns the
parts into that platform's posts with `thread_split.thread_posts`: a part over the
limit is split again -- paragraph, line, sentence, word, and only a single word
longer than the limit is cut -- never trimmed; numbering keeps room for " 999/999"
free so a suffix can never push a post over. The Check button shows that same split.
The first post goes through `adapter.post`; the replies (`post_reply`, each
answering the one before, Bluesky also naming the root) go out only *after* its
success is committed, exactly like the link comment, so a failed reply stops the
thread and never fails the post -- a retry would otherwise send the first post
again. Progress (`posts`, `sent`, the root and latest ids, `dry_run`) is saved on
the success `post_log` row with the first post and re-committed after every reply,
so `finish_thread` (the dashboard's "Finish thread") starts at the first reply that
did not go out, under the send lock. A thread begun as a dry run finishes as one.
Retryable reply errors get two quick retries (`THREAD_REPLY_DELAYS`). Photos go on
the first post only.

**A thread can be typed as "---" lines in the message box** (`services/thread_marks.py`, the
curator's draft box works the same way). Compose and the edit page read a `custom_text` post whose
text has two or more posts between lines of `---` (or an em/en dash alone on a line, which
autocorrect makes of them) and store it exactly as the "Make it a thread" boxes do
(`options.thread`, `custom_text` the parts joined), so sending, Check and the edit rules are
unchanged. A line at the top of a post -- `@photo 2` / `@photos 1,3` (the numbers of the attached
photos), `@tags #a #b`, `@topic Economy` -- sets that post's own photos, hashtags and Threads topic
and is never sent. Said, not healed: a bad directive, a photo number the post does not have, or a
lone post that starts with a directive is refused. Line breaks are normalised to `\n` first (a
browser sends `\r\n`). Photo directives replace the "Post n" photo pickers for a marked thread; the
counters (`threadParts` in `platform_form.js`) show the longest post and the auto-thread offer
steps aside. A thread already saved as boxes still edits as boxes.

**A post can be a thread only where it is too long** (`options.auto_thread`). Compose
offers it once the message is over a ticked threading platform's limit, or fits but
its hashtags would not (`post_extras.js`); content_builder then makes the text a
one-part thread, which `thread_posts` splits only where it is over -- everywhere it
fits it stays one post. **A post's own hashtags** (`options.hashtags`, the key curator
news posts already used; `custom_text`, threads, `image`, `custom_card` before the
standard tags) go through the same `_fit_tags` as quote tags, so `uses_hashtags`
keeps them off Reddit and Threads and a tag that does not fit is dropped on that
platform with any after it. On a platform where the post *is* a thread they are
never dropped: `thread_posts(tail=...)` puts them on the last post, or a post of
their own when it is full -- the operator's rule then; it is now "never a post of only
tags", see the links entry below.

**A thread's posts each carry their own photos, hashtags and Threads topic**
(`options.thread.meta`, one dict per part, read only through `thread_options` /
`content_builder.part_meta`; stored only when some part uses it, so a plain thread
keeps its old shape). Photos are positions in `options.image_paths`; Compose sends
`photo_post` (one value per photo, the number of the box it goes on, boxes counted
blank ones included) and `place_photos` stores nothing unless a photo is on a later
post -- all on the first is how threads always went. `PostContent.thread_images /
thread_hashtags / thread_topics` are aligned with `thread`; `split_thread` reports
`origins` (which part each post was cut from) so a part's photos go on the first
post cut from it, its tags on the last, its topic on all of them. Per-part tags are
fitted like the post's own (never a post of only tags; a part's tag is not repeated
by the post-level line; same-line join on the last post), and are not used where
`uses_hashtags` is False. A topic needs `topic_option` (Threads); a post with no
topic of its own gets none -- replies never inherited the post's. `post_reply` takes
`images`, and the progress saved on the success log (`media`) is what
`finish_thread` replays, so a finished thread sends the same photos. A photo gone by
then is left off and counted in `skipped_images`, not a reason to stop the thread
for good. Threads' topic on a *reply* is unverified against the real API: if Threads
refuses one (invalid content) the reply is sent without it. The curator API takes
`thread_meta` (422 for a photo it did not send or a bad topic, never healed).

**GIFs are the one photo that is not turned into a JPEG.** An *animated* GIF is
copied byte for byte to `generated/post-<id>[-n].gif` (`make_public_gif`;
`copy_variants` lists every file a position can have so cleanup finds the `.gif`
too); a still GIF is an ordinary photo. `supports_gif` (Mastodon, Facebook) says who
can send one -- Bluesky, Threads, Instagram, Reddit cannot as built, and a post with
one is refused *for that platform* (`_check_gifs`; Compose's notes refuse it at once,
as for any shaping problem). A GIF goes in a post of its own: never beside another
photo, which for a thread means placing it alone. The editor is not offered for a GIF
(it would keep one frame). Nothing here has run against a real platform.
`services/gif_catalog.py` searches GIPHY (`GIPHY_API_KEY`, `GIPHY_RATING`; blank key
= the picker says how to get one, uploads still work): like the meme catalog it
stores nothing, fetches only from GIPHY's media hosts over HTTPS with each redirect
checked, only for an id GIPHY itself answered for, size-capped to `MAX_UPLOAD_MB`
(it picks the largest rendition that fits) and must decode as a GIF; the picker
shows "Powered by GIPHY" as GIPHY asks. Tested only against `httpx.MockTransport`.

**Compose has no post type to pick for an ordinary post.** The kind select sits in a
fold for the one thing made differently (a quote from the library, as text or as
a card); "Make it a thread" swaps the message box for the thread boxes by setting
the same select to a `thread` option only that button chooses, so every
`data-when-type` rule and the server's `content_type` values are unchanged. A post
with only photos needs no type either (`custom_text` takes images and an empty
message), and `image_alt` is stored for any `custom_text` post.

**A quote card on your own photo is made like a meme, not chosen as a post type**
(`templates/_quote_card.html`, `static/js/quote_card.js`, the "Make a quote card"
button beside "Make a meme" on Compose and the edit page). The dialog draws the card
with `POST /api/compose/card-preview` -- the same `render_custom_card_sync` the
`custom_card` post used, so the preview is the picture -- and "Add to the post"
fetches that JPEG into the post's ordinary file input, where it is a photo like any
other (place it on a thread post, edit it, trim it). The dialog sits *outside* the
post's `<form>` with its own: its fields carry the names the server reads
(`card_text`, `card_layout`...) and must not be submitted with the post. Its ids are
prefixed (`card_style_fields(..., idp="qc-")`) because the library-quote block in the
fold still uses the unprefixed ones and ids must be unique per page. `custom_card`
remains a valid `content_type` on the server (old posts, their edit and duplicate
pages) but Compose no longer offers it, which also dropped its "add the standard
hashtags" tick -- the post's own Hashtags box does that.

**`published_posts` is the record for analysis; `post_log` stays the authority on
"already sent".** One row per successful platform send: the permalink and
`external_id` (the id an API takes to fetch the post, never a container id), the
exact text that platform received, the hashtags added, and the render context
(card theme/preset, photo, credit line) -- plus a snapshot of the quote, because
the quote can be edited or deleted later. `already_succeeded()` reads `post_log`
and must never be pointed at this table: a bug here must not be able to cause a
double-post or block a retry. Rows are written in a savepoint next to the log row
(`_record_success`), so if the history row fails only it is rolled back and the
log row -- the evidence that stops a double-post -- still commits; building the
row is guarded the same way (`_safe_published_row`). A retry never edits an
earlier row: a platform that failed on attempt 1 and succeeded on attempt 2 keeps
its `failed` log row and gets a new history row with `attempt_number=2` and
`prior_failures=1`. Attempt numbers are `1 + max(logged attempts)`, not
`retry_count + 1` -- the manual Retry button does not reset `retry_count`, so the
old formula gave two attempts the same number. Every foreign key is SET NULL so
deleting a post or quote never erases the fact that something was published.
`origin` is `system` for what this app sent and `manual` for a post found on an
account that it did not send; `status` is `live` until the post is confirmed gone,
then `removed` (see the engagement entry below); the Quotes filters exclude both
kinds. The migration backfills from `post_log` (permalink only where it can be read
back safely: Mastodon's stored response, Facebook's id).

**Each post's numbers are read 1, 7, 15 and 30 days after it went out, and kept**
(`engagement_snapshots`, `services/engagement_service.py`, the operator's choice of
checkpoints). Never overwritten: the history is what shows growth, and what the
curator learns from. A late reading takes the latest checkpoint whose time has come
(`due_checkpoint`), so a post first read at 20 days gets one "15", not three; "Refresh
now" readings are checkpoint 0 and count for none. The scheduler does not poll for
these: the daily refill runs `engagement_service.daily()` (due readings, then account
matching) and registers a one-shot `metrics:<id>` job for every checkpoint due within
`JOB_HORIZON`; a restart loses those jobs, which is why the daily pass -- and one a few
minutes after startup -- takes anything overdue. A NULL number means the platform
does not report it (Bluesky has no views), never zero. Readings never touch posting:
errors are recorded per platform in `app_settings` (`engagement_status`) for the
Results page, which names a missing permission. **A failed reading is also kept on
its own post** (`published_posts.extra["read_error"]`, cleared when it next reads),
and when others on the same account were read in that pass the platform's message
says how many failed rather than repeating Meta's text as if the token were bad:
Meta refuses some single posts with code 10 ("missing permission ... or does not
support this operation") while every other post reads, and that once looked like a
broken token on the page. **Facebook answers a deleted Page post with that same code
10**, not 100/33, so `graph_get(account_path=...)` asks again with the same token: the
Page reads but the post will not give even its `id` -- gone (a sighting; `seen_gone`
still wants two a day apart); the post gives its id -- it exists and only its numbers
are refused; the Page will not read -- the token. A "gone" answer counts as the
account answering, so it clears the platform's warning like a reading does. Credentials are read directly, not
through `registry.get_adapter`, which would stand a dry run in; `dryrun-` ids are
skipped. Adapters opt in with `supports_metrics`, `fetch_metrics` (raises `PostGone`
when the platform says it does not exist) and `list_recent` (top-level posts only --
no replies, which is what a thread's later posts and link replies are, and no
reposts of others). Bluesky reads the public AppView (`public.api.bsky.app`), no login.
Meta's basic counts and its insights are separate calls (`meta_graph.graph_insights`),
so a token without the insights permission still yields likes and comments; every
Threads number is an insight. Facebook reads `post_media_view` and
`post_total_media_view_unique`: Meta retired `post_impressions(_unique)` for every
API version and answers them "invalid metric" (code 100) -- which read as "not
offered" on the Results page however the token was set up. On a code 100 the metrics
are asked for one at a time, so one Meta retires next costs only itself and is named. **Matching the accounts**: once a day each account's
last `MATCH_DAYS` are listed; a post not in `published_posts` is added as `manual`
(the unique `(platform, external_id)` makes a race harmless), and one of ours missing
from the listing is looked up directly -- only "does not exist" on two days at least
`GONE_CONFIRM` apart marks it `removed`, never a listing miss alone (listings page and
lag; Meta's code 100/33 can also mean a permission). Reading back has only run against
fakes: this environment reaches none of the six platforms, Bluesky's public API
included. The curator is handed every reading for its posts in `GET /api/curator/posts`
(`platforms.<name>.engagement`, plus `live`).

**Comments are read with the numbers, and kept** (`post_comments`, `engagement_service.read_comments`,
2026-11-09). Right after a reading is committed, the post's comments are asked for through the adapter's
opt-in `supports_comments` / `list_comments` (Bluesky's public `getPostThread`, Mastodon's
`/statuses/{id}/context`, Facebook's `/{post}/comments?filter=stream`, Instagram's `/{media}/comments` with
`replies`, Threads' `/{id}/conversation`; Reddit is not built), every depth flattened with its parent, at
most `MAX_COMMENTS` (200) a post. Only the post itself is asked, a thread's first post included: each
platform that threads returns replies at every depth from there, the thread's own later posts among them.
Upserted by `(platform, external_id)`, so a later checkpoint updates likes and edited text and moves
`fetched_at`, which the export's `since` re-reads by. `own` is the account itself (the author is its
handle, its Mastodon account, its Page, its Instagram user, or Threads' `is_reply_owned_by_me`): kept,
never counted as what others said. A failure never touches the reading: it goes to `comment_errors` and
`extra["comments_error"]`, and the Results page's Accounts table has a Comments column naming the
permission (`comments_permission`: Facebook pages_read_engagement and pages_read_user_content, Instagram
instagram_manage_comments, Threads threads_read_replies -- from Meta's docs, unconfirmed on real
accounts, like all of Meta here). Read only: nothing replies, hides or deletes. Exported as
`/api/export/comments` for the metrics app, which does the analysis.

**The accounts' full history is loaded on request** (`services/history_service.py`, Results →
Accounts → "Load full history", the operator's choice: the metrics app's all-time analysis needs
every post, not just the last 30 days). It pages each platform's `list_recent(EPOCH, max_pages=
HISTORY_MAX_PAGES)` back to the account's first post and adds unseen posts as `manual` through the
same `engagement_service.import_remote` the daily match uses, so re-running adds nothing twice.
Posts older than `BACKFILL_DAYS` with no reading get one, labelled by `due_checkpoint` (30), at most
`READS_PER_RUN` a run with a pause between calls; a platform failing `GIVE_UP_AFTER` times in a row
waits for the next run, and the daily pass keeps reading them with what is left of `MAX_PER_RUN`.
Follower counts have no history (platforms give today's number only), so they start when this app
first recorded one. `/api/export/*` is unchanged: the rows reach the metrics app by its ordinary pull.
Only run against fakes here.

**The Quotes "Posted" filters read `published_posts`, not `quotes.last_posted`.**
`last_posted`/`times_posted` are rotation state and the Reset cooldown button
clears `last_posted`, so a filter on them would forget a quote the moment it was
reset. The platform and date window are applied *inside* the per-quote aggregate
(`services/quote_history.py`), so "posted to Instagram in the last 7 days" counts
only that; "never posted" with a platform means never posted *there*.

**Quote search is smarter `LIKE`, deliberately not FULLTEXT** (`services/quote_search.py`):
every word must match in any order, `"phrases"`, `-exclusions`, `#id`; matched
against text, author name and field, and source. Typographic quotes and dashes are
folded on both the query and the stored text (a `REPLACE` chain), and `%`, `_` and
`\` typed by the user are escaped -- before this, `100%` matched everything.
FULLTEXT ignores words under three letters and stop words and matches whole words
only, which makes partial typing feel broken; a few tens of thousands of quotes do
not need it.

**A `custom_card` post is a quote card from the operator's own photo and words, and
is not in the quotes table.** No author, field, cooldown or rotation counters --
`quote_id` is NULL and the words live in `options["card"]`, with the caption in
`custom_text`. Every card layout is available (see the card style entry); it
renders through `render_card_sync(duotone=..., upright=True, style=options)`. Duotone is per post. Colours are
resolved to hex **at Compose time** and stored with the post, so a later Settings
change cannot restyle a scheduled card. `normalise_card_options` is the only reader
of these options (whitelists, clamps, strict for a submitted form, healing for a
stored row). Unlike a database card there is no plain-gradient fallback: an
unreadable photo is refused, because the photo is the point. `upright=True` applies
the photo's EXIF rotation, which author photos never needed but phone photos do.
`CardRender.fits` is False for text that cannot fit -- height *or* a single word
wider than the box (height alone called that a fit).

**The Compose preview is the same render as the send, so it can be trusted.**
`POST /api/compose/card-preview` calls `render_custom_card_sync` with the same photo
and options the post will send, and a test asserts the preview and the posted card
are byte-identical in both layouts (rendering is deterministic). The photo goes up
once and waits under a 32-hex token in `uploads/previews/` (private); later tweaks
send the token, and the submit clears the file input so it is not uploaded twice. The
token is matched against a strict regex before it touches a path, and only the
scratch folder is searched. Renders take a per-event-loop lock so typing cannot pile
them up on a one-CPU droplet. Preview scratch (the photo and `generated/preview-*.jpg`)
is pruned by `cleanup.py` after a day whatever `--days` says. Sending renders
`generated/post-<id>.jpg` -- the name image posts use -- so the public URL, the
Instagram crop, retry reuse and delete-after-posting need no special case.
"Add the standard hashtags" is opt-in per card and has no label tag (no author field).

**`AUTHOR_FIELDS` is a fixed tuple in `app/models.py`, not an ENUM.** Fixed
because free text means "draw from Self-Help" silently missing a typo'd
"Self Help"; not an ENUM because adding a category should not need a
migration. Importers only accept a value already in the tuple.

**Generated cards are public; uploads and author photos are not.** Instagram's
publishing API fetches media from a URL rather than accepting bytes, so
`/media/generated/` has to be reachable without a cookie. Nginx serves it
directly in production.

**`quotes.char_count` is stored, kept correct by `@validates("text")`.** It
exists so the Quotes page can filter on length with an index and a bulk prune of
overlong quotes is a plain `WHERE char_count > N`. The validator on `Quote.text`
is the single place that sets it, so Compose, CSV import, the Wikiquote script
and any future edit stay in step -- never assign `char_count` by hand, and a
raw `UPDATE quotes SET text = ...` will bypass it. The migration backfills
existing rows in place with `CHAR_LENGTH(text)`. It counts the stored text
only, not the posted form with the author wrapper.

**Card theme presets: three built-ins in code, custom ones in `app_settings`.**
`BUILTIN_CARD_PRESETS` (Blue is exactly the pre-theme colours) are never stored,
so they cannot be deleted or drift. Custom ones live under `card_theme_presets`;
a malformed stored entry is skipped on load rather than breaking Settings, while
saving still rejects bad names and colours. Names are compared case-insensitively.

**Author photos from Wikipedia keep free licences only** (`services/wikipedia_images.py`):
public domain, CC0, CC BY, CC BY-SA -- never NC or ND. Wikiquote itself has almost
no images, so this reads the Wikipedia lead image and Commons' licence metadata.
`author_images.credit` / `license` hold the attribution, and a quote card prints
it (`attribution_line`, small, bottom-left of the photo half) for CC BY and
CC BY-SA photos only -- never for public domain, CC0 or an uploaded photo, and
only when the photo actually rendered. It is folded into `_cache_key()` only
when present, so cards that owe nothing keep their cached files. Image posts and
plain quote posts carry no card, so they print no credit. Narrow `ACCEPTED` to
public domain and CC0 to stop owing any.
`import_author_photo()` is the one place a photo is fetched and stored: the
Authors page button and `scripts/fetch_author_photos.py` both call it. The script
only touches authors with no photo at all, so it never adds a second face to
someone whose pool you curated by hand; `--author` overrides that for one name.

**A library quote card's alt text describes the picture, never the quote**
(`image_service.card_alt_text`, `colour_tone`; used by `_build_quote_content` for
`quote_image`). The quote is already the post's text, so an alt text that repeated it
told a screen reader the same words twice and said nothing about the image: "An image
of <author> [by <photographer>] in <tone> tones with the provided quote." The
photographer is named only where the licence owes a credit (`RenderedCard.credit_name`,
set under the same `needs_attribution` rule as the printed line), and a photo is only
claimed when one actually rendered -- otherwise "A quote card for <author> in <tone>
tones", and with no author "An image with a quote on it". The tone comes from the
Settings theme's two colours: near-grey is "black and white", otherwise the hue of the
stronger colour as a plain word, warm oranges and yellows on a dark card as "brown".
Instagram's per-post Photo description still wins; plain `quote` posts with an uploaded
photo and the quote-card dialog's pictures keep their own alt behaviour.

**Wikiquote imports skip non-English text** (`looks_english`, a stopword-ratio
test with no language library): English pages quote some people in the original
language, and a German bullet under an English author is worse than a lost quote.

## House style

- All datetimes in the database are naive UTC. Cross into local time only
  through `app/timeutils.py`.
- Adapters raise `PlatformError` with `retryable` / `rate_limited` /
  `invalid_content` set. The retry logic reads those flags; getting them wrong
  means a permanent failure gets retried three times, or a transient one does
  not. Set them from the HTTP status and the platform's own error code, never
  by matching on the exception's text -- `str()` on an atproto
  `RequestErrorBase` is the repr of the whole `Response`, so a substring test
  matches whatever happens to be in a header. Reddit's comes from
  `RedditAPIException.items[].error_type` (`RATELIMIT`, else the content's fault)
  and the HTTP status. Each adapter has a `_classify`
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
- A number or date from a form or query string goes through `app/form_values.py`
  (`digits`, `finite`, `day`), never a bare `int()` / `float()` / `.isdigit()`.
  Each was a 500: `"²".isdigit()` is True and `int("²")` raises; `float("inf")`
  parses and `round()` of it raises OverflowError past the `except ValueError`;
  `9999-12-31` parses and the day after it does not exist. Anything that becomes
  a `timedelta` is capped too (`MAX_SHIFT` for bulk moves, `MAX_LAST_DAYS`).
  Compose checks a quote still exists and the title fits its column *before* the
  insert, and discards the uploads if the insert fails anyway.
- Redirects that carry a message go through `app.redirects.see_other`, which
  encodes it. These messages are built from user input, and interpolated raw a
  `#` truncates the message and an `&` splits it into a second parameter.
- `add_header` in Nginx does **not** inherit into a location that sets one of
  its own. `deploy/docker/nginx.conf` repeats the four security headers in every
  location that adds a header; forgetting to silently drops all of them for
  that path, which is how `/media/generated/` was served without `nosniff`.
  `proxy_set_header` works the same way, so those are set at server level only.
- Jinja: do not name a template context key `values`, `items` or `keys` —
  Jinja resolves `obj.values` to the dict method before the key. That cost a
  500 once.
- Pasted and dropped photos go into the ordinary file input through a
  `DataTransfer` (`static/js/image_drop.js`), so the server sees a normal
  upload and applies the same checks; there is no second upload endpoint.
  Thumbnails are built with elements, not `innerHTML` -- a file name is
  whatever the operator's computer called it.
- **Every photo the drop box takes is turned into a JPEG in the browser**
  (`photoAsJpeg` in `image_drop.js`; the curator has the same copy). A pasted
  photo is the PNG the clipboard made of it, and a picture saved from the web is
  often WebP or AVIF under a `.jpg` name, which the browser then labels by the
  name -- so `save_upload`, which takes the suffix from the client's type, stored
  the wrong kind. Kind is read from the first bytes: a real JPEG is kept byte for
  byte and relabelled if need be, a GIF is kept (it may be animated), anything
  else the browser can draw is redrawn on white at most 4096 px on its long side.
  One it cannot draw (HEIC outside Safari) goes up as it was and the server judges
  it. `count()` includes photos still converting, and a form submitted meanwhile
  waits, then resubmits with the same button.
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
before the rollback. The same holds in app code, and it has bitten three times:
a loop that rolls back must not read the rows it loaded before. The engagement
pass reads ids and times up front and `session.get`s each row as it goes (a listing
naming a post twice hit the unique key, rolled back, and the next row read ended
the daily pass); `posting_service._rollback_and_reload` reloads the send's rows
after a note fails to save, so a failed link-comment note cannot fail the send.

**A test that previews from *now* must not assert an order.**
`preview_occurrences()` starts at the current time, so which slot comes first
depends on when the suite runs. Four tests asserted a fixed order and failed
between 11% and 46% of the day; they passed in CI and on the machine they were
written on, and blew up on a fresh clone at lunchtime. Assert the set and the
alternation, or pin the clock by passing `after=` to `next_occurrence()`. Never
hardcode a future date either — it expires.

Code under test commits, so assertions that read back state written by another
session need `await session.rollback()` first to drop the read snapshot.

**Pin the clock for any assertion about a sequence of occurrences.** Pass
`after=` to `local_times` / `next_occurrence` rather than reading the real
`now`. Five tests did not, and were failing on their own schedule: "the next
four runs of 09:00 and 12:30" started at 12:30 for three and a half hours a
day, and the ones naming a date were due to fail for good once that date
passed. A sweep with `now` pinned across the clock and into 2030 is how they
were found.

**A concurrency test has to stage a pool with no ties.** Both rotations break
ties with `RAND()`, so overlapping sends against a pool of never-posted quotes
land on different rows often enough to pass by luck -- the first cut of
`tests/test_concurrency.py` caught the bug in one run out of three. Give the
rows distinct `times_posted` / `last_used` and there is exactly one correct
pick at each step, which fails every run without the fix and passes every run
with it. Assert on the *delta*, since the staged rows no longer start at zero.

**A tamper in a test has to be a real change.** The session signature is a
160-bit HMAC in 27 base64 characters, so the final character has 2 bits that
decode to nothing and four different characters give identical bytes.
Flipping the last character was a no-op 5.6% of the time, which is exactly
how often that test failed.

## UI conventions

**Changes go to `main` once the operator has approved the plan and tests and ruff
pass** (operator's standing instruction, which replaced the UI-only rule): no side
branches. Nothing deploys by itself -- the server updates on a manual `git pull`
and image rebuild (deploy/DEPLOY.md, "Updating") -- and git keeps every step
reversible.

**The header is sticky and each page supplies its own "Jump to" row.** `base.html`
renders `{% block jump %}` as a second row under the page links, and omits the row
when a page leaves it empty. Every anchor must be an `id` on that page --
`tests/test_ui_pages.py` checks it, and checks no page repeats an id (a pasted
section once left two `#card-preview-img`). `html { scroll-padding-top }` in
`app.css` keeps a jumped-to card out from under the header; raise it if the header grows.

**Platform choice lives inside the post block, not in a card of its own.**
`templates/_platforms.html` has `platform_picker` (compact chips with an icon and the
platform's text limit -- Compose turns it into a live `n/limit`, yellow at 85%, red
over, coloured only for ticked platforms) and `platform_details` (the inputs only one
platform reads, grouped into **one box per platform**: all of Reddit's together, all
of Instagram's together). On Compose both sit in the "What to post, and where" card --
chips above Type, boxes directly under the message and ahead of the tall Images
drop zone -- because the operator's complaint was scrolling between writing a post
and choosing where it goes. A box is shown only while its platform is ticked, and the
script *disables* the inputs in a hidden box so a half-typed subreddit is not
submitted for an unselected platform; `required` applies only while ticked. The Reddit
title is the one input in a box that is not an adapter option (`headline=true`).
Field names stay `opt__<platform>__<key>`, so the server is unchanged. A schedule's page (`/automation/<id>`)
mirrors Compose: one "Schedule" card (turn it on, how often and time slots side by side, stacking
below 900px, then save and preview) and one "What gets posted, and where" card (chips, type and author fields,
platform boxes, then the card design), using the same macros. `p.selected` /
`p.option_values` exist only there. Help text is a tooltip, to keep the boxes short.

**Scheduled posts are edited under a row lock, and who owns a post decides what
can change** (`app/routes/post_edit.py`). The save takes `SELECT ... FOR UPDATE`
and re-checks `pending` -- the scheduler's claim is a conditional UPDATE, so it
waits and then claims the edited row or finds it taken; an edit never lands
mid-send. Uploads are saved before the lock, never while holding it. The kept photos are
positions in the list read *before* the lock, so the save is also refused when the
locked row's `image_paths` differ from it -- another save could have reordered them. The
Automation page's own series cannot be edited or bulk-changed here (that page
owns it). A curator post's text, title, platforms and time can change, never its
link or photos (they belong to the story) and it cannot be made to repeat; the save
is refused unless every platform would take it, as the hand-off is, and stamps
`options.edited_at`. `GET /api/curator/posts` then reports the wording under
`content`, and the curator keeps it as the approved text its drafts learn from --
the operator's decision: the final wording is their voice. Changing a
post's photos deletes its `post-<id>[-n].jpg` copies, because a send reuses a copy
that exists and would otherwise send the old photo at that position. "Delete" on a
pending post is the old cancel (it stays in history, "Send anyway" revives it);
"Remove" drops a *cancelled* row for good, refused once any platform succeeded
(its `post_log` goes with it) and for curator posts (the curator asks by id).
Duplicate builds a new manual post from the same form, with its own copies of the
photos. The Check button and the curator's validation share `services/post_check.py`.

**The calendar projects repeating series; it does not only show rows**
(`services/calendar_service.py`, `/posts/calendar`). A series is one pending row,
so shown as stored a daily schedule would be one entry and every other day would
look empty. Each pending series is walked forward with `next_occurrence` -- the
scheduler's own function -- and those entries are marked projected; empty-day
detection (the calendar's warning and the dashboard's "next 14 days") counts them.
Days are local days. Dragging a post to another day goes through the bulk move with
`unit=days`, which moves by *calendar* days in local time (`shift_local_days`): 24
hours in UTC would turn a 9am post into 8am or 10am across a clock change. Only a
pending post that is not the quote schedule's own is draggable, and a past day is
not a drop target. "+" on a day opens Compose with `?at=`, read only if it parses.

**The photo editor runs in the browser, and its output is an ordinary upload**
(`static/js/image_editor.js`, `templates/_image_editor.html`). Crop (shape
presets incl. Instagram's 4:5 and 1.91:1), turn and flip, light and colour,
words and a border are drawn on a canvas and the result replaces the photo in the
file input, so the server sees a normal upload and applies the same checks -- no
editing endpoint, no Pillow work on the 1-CPU droplet, and what the preview shows
is the file that is sent. One `composite()` draws the preview and the kept photo
alike (long side capped at 2048, the server's `POST_IMAGE_MAX_SIDE`). Light and
colour are done pixel by pixel and blur by shrink-and-grow, not canvas `filter`,
which not every browser has, so an edit is the same everywhere. A flip mirrors in
the finished photo's frame, after the turn. Edits never stack: `editHistory` (a
WeakMap from edited File to original + settings) reopens the original with the
settings last used, and Reset goes back to it. On the edit page a photo already
on the post opens from its `/media/uploads/` URL; the edited copy is added as a new
photo and the original unticked, so Discard leaves the post as it was. The
original of a saved photo is not kept on the server, so a second edit there
starts from the first edit's result.

**Memes are drawn in the browser too, and nothing of them is stored**
(`static/js/meme_maker.js`, `app/routes/memes.py`). Four layouts -- classic top and
bottom, a caption band above, two panels compared, a framed poster -- plus "just the
picture", with words that shrink to fit, drawn at 1080 wide and added to the post as
an ordinary photo (so it can still go through the photo editor). It reuses the
editor's helpers, so `image_editor.js` loads first. A picture of the operator's own to
make memes from is a library photo ("Your library" tab, "Save to the library"); the
meme maker used to keep its own templates in `media/memes/` listed in `app_settings`
(`meme_templates`), and `library.absorb_meme_templates` moves any of those into the
library at startup, then deletes the setting and the folder.
The meme font is Anton (SIL OFL, `static/fonts/anton-*.woff2`, licence beside it),
from npm's `@fontsource/anton` because GitHub downloads are blocked where this was
built; Impact is not free to ship. It is a browser font only -- Pillow never needs it.

**The meme maker can ask Ollama for ideas** (`services/meme_ideas.py`, `POST /api/memes/ideas`, "Meme ideas
from your PC's model" atop the Browse tab, shown only with `OLLAMA_URL`). The model gets the post's words and
a shortlist of real template names -- two-box ones only, Imgflip's first since its list is in order of
popularity, one per name -- and answers with three ideas (template and top/bottom captions). A text model
cannot see the pictures, so it chooses by name and what it knows of each meme; well-known templates are
why the shortlist is the popular ones. Every idea is checked: a template not on the list is dropped, never
matched loosely, with one retry when none is usable; captions are trimmed. "Use this" goes through the
same `useCatalog` as browsing (the picture still comes through the checked catalog route) and fills the
classic layout's two captions. The prompt forbids inventing facts or putting words in a real person's
mouth, and the page says to check -- nothing is posted from here.

**Compose's "Summarise this link" writes a briefing of an article in a tone the operator
picks** (`services/summary.py`, `services/article_text.py`, `services/summary_tones.py`,
`POST /api/compose/summarise`, the operator's design, 2026-12-04; the curator's Draft a summary
follows the same rules in its own code). Connected prose of at most 500 characters, the way an
aide briefs a CEO or a politician -- never a list of highlights -- crediting "according to <the
outlet>" (the page's `og:site_name`, JSON-LD publisher, else the host). **Tones**: three styles
(Neutral briefing, the default; Bottom line first; Plain-spoken) and six emotions (sad, angry,
happy, hopeful, worried, surprised); an emotion is the account's voice, the facts and the credit
stay neutral. **The keys are the curator's** (`curator/tones.py`): a curator summary arrives with
`summary_tone`, Compose stores the same key in `options.summary_tone` (only when the model wrote
the message: a hidden field the page clears if the box is emptied), and the export sends it as
`summary_tone` for the metrics app. Add a tone in both apps, never rename a key; an unknown key is
dropped, not refused, since it only labels the post. In a wording A/B test only A keeps the tone.
**The article is read in full first**: a Google News link traded for the article's own (a copy of
the curator's `links.py`), every hop checked to be a public address (as for Bluesky's cards: the
text becomes a post, so a link must not reach the home network), the text pulled out with the
standard library. **Anything less than the whole article is an error starting "Couldn't read full
article"** (the operator's wording; 422): a 401/402/403/451, a page marked not free or showing a
subscription notice with little text, too little text at all, or the model answering `complete:
false` -- a backstop for a teaser the code let through, so heeded only under
`PAYWALL_TRUST` characters (it called NASA's whole 5,000-character article partial). **Checked in code** (`summary.problems`):
the credit, no link, hashtag or list line, no number the article does not give, 500 characters;
one correction round, then a refusal, never a patch, as for A/B wording. The 20 most recent posts
in the same tone (Compose's or the curator's) go in the prompt as the operator's voice, and a long
prompt asks Ollama for a context window that fits (`ollama.context_for`: its default cuts a long
prompt silently, from the start). Nothing is stored but the tone; the button is in a fold under the
message box, shown only with `OLLAMA_URL`. The curator's style note is the curator's alone.
**A site that shows its articles only to a browser is read by the PC's Chrome**
(`services/page_reader.py`, `READER_URL` / `READER_TOKEN`; blank never asks). The reader itself
lives in the curator's repository (`pagereader/`, its CLAUDE.md says why and how it is locked
down): The Atlantic answered 403 for a gift link, browser headers or not, while the PC's Chrome
read it whole. `article_text.read` asks it only after its own request was refused, cut off or
came back short (`ArticleUnreadable.browser_may_help`) -- never for a 404, a non-HTML page or an
address that is not public -- and what comes back goes through the same `extract` and `judge`.
Every error says whether the PC was asked and why it could not help. The app reaches the PC
through `egress`, like Ollama.

**Several memes can be made in one go** ("Add, then make another" in the maker, `finish()` in
`meme_maker.js`). It hands the meme to `onApply(file, more)` and leaves the dialog open with the
picture and words as they were, so the next meme is a tweak. Opened from the curator's popup,
`deliver(..., more)` skips `window.close()` and the curator keeps listening to that popup until it
is closed; plain "Add to the post" still closes, as before. The photo limit still applies (extras
past it are dropped by `image_drop`).

**A meme can carry more pictures and any number of text boxes, over its layout.**
`renderMeme` draws the layout, then `m.layers` (pictures the operator placed), then the
text boxes, so words always read on top. A layer is `{bitmap, x, y, w, ratio}`: `x`/`w`
are fractions of the canvas width, `y` of its height, and the height is *derived*
from `ratio`, so a picture is never stretched -- the corner handle and the size
slider both change the width only, clamped inside the canvas. Layers and text boxes
share one overlay and one drag handler (`startDrag(..., kind)`); layers come from a
file or, through `openLibraryPicker`, the photo library, are drawn from the full-size
bitmap (a transparent PNG stays transparent) and a GIF is its first frame. The
"+ Text box" / "+ Image" toolbar sits above the preview because the controls used to
be the last fieldset of a long side panel and were not found. Caps: 20 boxes, 12
pictures. Nothing is stored.

**The photo library keeps only what the operator chooses** (`services/library.py`,
`app/routes/library.py`, `/library`). The operator asked for this so memes would not
fill the disk: photos go in from the Library page, the "Keep these photos in the
library" tick on Compose and the edit page (off by default; on an edit only the photos
newly attached), or "Save to the library" in the meme maker. Each is stored once in
`media/library/` as the same normalised JPEG `make_public_jpeg` makes for a send, and
`sha256` is unique -- of the stored JPEG, but the *incoming file* is hashed and looked
up first, because a photo picked from the library arrives byte for byte and
re-encoding it would make different bytes and a duplicate. `MAX_PHOTOS` caps it.
**A post never points at a library file.** "From the library" fetches the file in the
browser and adds it to the post's ordinary file input (`library_picker.js`, through
`image_drop`'s `add`), so the server sees a normal upload and the post gets its own
copy in `uploads/`, which posting deletes as usual. Keeping is done after the post is
committed and can never fail it (`keep_quietly`). `/media/library/` serves only a bare
32-hex `.jpg` name, behind the login; `library/incoming/` holds an upload only while it
is normalised. Picking a photo sets `last_used`, and lists are most recently added or
used first; `created_at` is set from the app's clock for that comparison.

**Ready-made meme templates are browsed from Imgflip and Memegen, never stored**
(`services/meme_catalog.py`, `/api/memes/catalog`). Both lists are free with no key
and are merged and kept in memory for `CATALOG_TTL` (a site that is down leaves the
other's, and says so). Thumbnails load in the browser straight from the two sites
(`referrerpolicy=no-referrer`; there is no CSP to widen), but the picture a meme is
made from comes through `/api/memes/catalog/<source>/<id>/image`: a canvas that has
drawn another site's picture can no longer be saved. That route fetches only a link
that came from one of the two lists, only from `IMAGE_HOSTS` over HTTPS, and follows
redirects by hand so each hop is checked before it is requested -- otherwise it
would fetch any address it was handed. Answers are size-capped and must decode as a
picture; nothing is written to disk. A template with more than two text boxes opens
the "Just the picture" layout with one free box per label. **Free text boxes** go on
top of any layout; their place and size are fractions of the finished meme, dragged
on an overlay laid exactly over the preview canvas. Imgflip's list says how many
boxes a template has but not where, hence boxes the operator places. The response
shapes have only been tested against fakes: the build environment cannot reach
either site, so check the Browse tab on the droplet.

**Platform icons are vendored inline** (`templates/_platform_icons.html`, Simple
Icons, CC0, `currentColor`). A platform with no entry shows no icon, so a new adapter
does not break a page; add its path there to give it one.

**Static files are linked through `static_url()`, which adds `?v=<mtime>`.** Nginx
caches `/static/` with `expires 7d`, so an unversioned `app.css` stays in a browser
for a week after a deploy: new HTML, old styles (no pinned header, unstyled jump
links). Use `static_url('...')` for any new CSS/JS link.

**The pinned header must stay short on phones.** `.site-header` is sticky; at
narrow widths the page links scroll sideways in one row (a wrapped nav was 316px of an
800px screen). Keep `scroll-padding-top` roughly equal to the header height.

**Dragging a photo to reposition it has two exact-ness levels.** `initDragFocus`
(Authors dialog) drags the real `object-fit: cover` photo, so the mapping is exact.
`initCardDrag` (Compose, Automation) drags the *rendered card*, where the photo's
true overhang is unknown, so `DRAG_GAIN` approximates it. Both write the same 0-100
crop values the sliders do.

**The Authors page cannot add authors.** An author is created by adding a quote for
a new name on Quotes, which then also takes the note and field. An existing author
is never overwritten by that form.

## Meta platforms

**A publish whose answer was lost is never retried by itself** (the operator's
choice). `base.maybe_published`: a `ReadTimeout`, `ReadError` or
`RemoteProtocolError` (`SENT_THEN_LOST`) on the call that makes a post live -- or a
200 whose body cannot be read -- may mean it went up, and a retry is a fresh request
that would post it twice. The error says to check the account, then use Retry. Only
the publishing calls carry `publishes=True` (Facebook's feed and published photo,
Threads' and Instagram's `media_publish`; Bluesky's `send_post` through
`_send_failed`, which reads atproto's `__cause__`; Reddit's submit): creating a
container or uploading publishes nothing and still retries, and so does a connection
that never opened. Thread replies follow the same rule, so a lost reply stops the
thread for "Finish thread". Mastodon is the exception: its `Idempotency-Key` makes a
retry safe, and the key includes the photos' file names -- copies are named after the
post, so two photo posts with the same (or no) caption are two posts, while a retry of
one keeps its key; a key from the text alone made Mastodon drop the second as a repeat
and the app log it as sent.

**Bluesky logs in once per post, not per call.** `_client()` keeps the session on the
adapter, so a post, its thread replies and its link comment share it (a login per
reply could hit Bluesky's limit on new sessions mid-thread), and
`PlatformAdapter.close()` -- called by `posting_service` once a platform is done --
lets go of it. Its validation also checks the 3000-byte cap beside 300 graphemes.

**Meta adapters share `services/platforms/meta_graph.py`.** Graph reports
failures by numeric `code`, and that code -- not the HTTP status -- is what
decides the retry flags: 190 and the 200s are dead tokens, 4/17/32/613 rate
limits, 100/506 the content's fault. Facebook, Threads and Instagram all
reuse it rather than each having their own copy. `GRAPH_VERSION` is pinned;
moving it is a deliberate change. `public_url_for()` also lives here rather
than on either adapter, since Threads and Instagram need the identical check.

**Threads images need `settings.media_is_public`.** Meta fetches the image
rather than taking bytes, so `ThreadsAdapter.validate()` refuses an image post
when `PUBLIC_BASE_URL` is not public HTTPS, and refuses anything that is not a
generated card. Uploads and author photos are deliberately never public.
Facebook takes bytes and has no such restriction.

**Every Threads container is polled before it is published, text included.**
Meta's publish endpoint lags behind container creation and answers code 24,
subcode 4279009 ("does not exist") for a container made moments earlier.
`_publish()` retries that one answer with the *same* container -- never a new
one, which could post twice -- and `graph_error` marks it retryable so the
scheduler's backoff picks it up if the in-adapter attempts run out. Code 24
without that subcode is a genuinely missing object and is not retried.

**A Threads post's topic tag is a per-post option, not a credential.**
`post_option_fields` puts it on the Compose form the same way Reddit's
subreddit is, and `post()` only adds `topic_tag` to the container-create
call when one was actually typed in -- an empty param sent regardless would
be one more thing to guess whether Meta treats as "no tag" or a validation
error. Unverified against a real account, like the rest of this adapter.

**Instagram hits `graph.facebook.com`, not `graph.threads.net`.** Its
Content Publishing API is versioned and hosted with Facebook's, even though
its container-then-publish flow is shaped like Threads', not Facebook's own
direct-bytes upload. `InstagramAdapter.validate()` refuses a text-only post
outright -- Instagram has no such post type -- and refuses anything that is
not a JPEG, which today means anything the renderer did not produce, since
cards are JPEG-only. The container status field is assumed to be
`status_code` (Instagram's documented name) rather than Threads' `status`;
this, like the rest of the Meta work, has not been checked against a real
account -- `graph.facebook.com` and `graph.threads.net` are both unreachable
from every environment this was built in, so nothing Meta has only run
against `httpx.MockTransport`. Verify against a real account before relying
on it. The 100-posts-per-rolling-24h cap is `meta_graph.INSTAGRAM_POST_CAP`
(code 4, subcode 2207042 -- also unconfirmed), checked ahead of the generic
rate-limit branch the same way `CONTAINER_NOT_READY` is, and marked
non-retryable: unlike an ordinary rate limit, waiting out the scheduler's
retry backoff cannot clear a 24-hour window.

**Instagram's "description" is `alt_text`, not the caption.** The caption
was already `content.text`; there was no way to set the separate
accessibility field Instagram's own composer calls "Photo description".
`description` is a `post_option_fields` entry, same mechanism as Threads'
`topic_tag`, and wins over `content.image_alt` when set -- `image_alt`
still supplies the fallback content_builder already fills in for quote
posts, so a post made without touching the new field keeps behaving as it
did before it existed.

**Expiring tokens are renewed by `services/token_refresh.py`**, called from
the scheduler's daily refill -- not a loop of its own. An adapter opts in by
implementing `refresh_credentials()`. Bookkeeping lives in
`api_credentials.other_config` (`token_refreshed_at`, `token_expires_at`,
`token_refresh_error`); saving a new secret in Settings clears it. The first
sighting of a token only records a timestamp, because Meta refuses to refresh
a token less than a day old. A failed renewal must leave the old token in
place -- and one platform's failure, *whatever it raises*, never stops the others
(`_refresh_one` / `_check_one`; only PlatformError used to be caught, so one adapter
bug ended the renewals and the token check for every platform after it).
Instagram renews too, but only an Instagram-login token (`IG...`,
`refresh_access_token` with `ig_refresh_token`); `renews_token()` says so per
token, and one made through Facebook is skipped.

**Tokens that cannot be renewed are asked about, daily** (`token_refresh.check_tokens`,
after the refresh, plus Settings' "Check tokens now"). An adapter opts in with
`check_token()`; Facebook and Facebook-login Instagram ask Meta's `debug_token`
with the token itself (`meta_graph.debug_token`: `expires_at` 0 is "never", plus
`data_access_expires_at` and `is_valid`). The operator asked for this rather than
a date someone remembered: their Page token, made from a long-lived user token,
still came with an end date. A check that cannot reach Meta keeps the last good
answer and does not warn; a dead token, under `WARN_WITHIN` left, or data access
ending that soon does.

## Readings, failures, and what moved to the metrics app

**This app has no analysis pages.** The Analytics page (`/metrics`, its top-posts and digest
pages, `metrics_service`, `post_insights`, the NRC emotion list and VADER, the vendored Chart.js)
and the weekly digest (`weekly_digests`, dropped by migration `c6e2a8d40f17`) were removed on
2026-11-05, the operator's decision once the metrics app's versions were proven: each app one
job. This app posts, reads each post's numbers (Results) and reports posting problems. The
header, the dashboard's "Metrics" tile and "Best this week" link to the metrics app
(`METRICS_URL`); blank hides them.

**Failed posts are a list to fix, not a measure** (`/results/failures`,
`services/failure_report.py`, linked from Results and the dashboard's "Failed (24h)"). Each
failed or partial post with what each platform said and a Retry button; a post's *latest*
`post_log` row per platform decides, so a platform that failed and then succeeded on retry is
not listed. The operator asked for no failure rate, counts or chart.

**Profile visits are not collected** (the operator chose followers only). Followers are
`account_snapshots` -- one row per platform per UTC day, replaced if read twice -- read by
`engagement_service.record_followers` in the daily pass, one adapter's failure never
stopping the others and kept apart from the post-reading errors (`followers_error` in
`engagement_status`). `PlatformAdapter.fetch_followers` returns None where a platform
does not say (Reddit). Threads' `followers_count` insight and every Meta call here have
only run against `httpx.MockTransport`; check them on the droplet.

**"What type of post is this" is `services/post_kinds.py`, in one place.** `content_type`
is how a post is *built*; the operator also means "is it a thread" and "did a photo go
with it", and a post found on an account that this app did not send has no content type
at all. `post_kind()` folds those into one `Kind(key, label)`: a thread wins over the
plain text or news type it was built as, a text or quote post with photos becomes "Text
+ photo" / "Quote + photo", `origin = "manual"` is "Posted outside the app", and an
unknown type shows its own name instead of failing. Thread-ness is read from a sent row's
`extra.response.thread` (the progress saved with the first post) or `extra.thread`, and
from a queued post's `options.thread` (`content_builder.thread_options`). Lists use the
Jinja globals `kind_of_scheduled` / `kind_of_published` and the `_kind_badge.html` macro;
`calendar_view.TYPE_NAMES` is now just `post_kinds.CONTENT_TYPE_NAMES`, so there is one
list of labels. The export sends it as `kind` / `kind_label`, which the metrics app's
"Post types" reads.

**A thread is one row, read as a whole.** A thread (Bluesky, Mastodon, Threads share the
code) gets one `published_posts` row per platform, for its *first* post: `text_sent` and
`external_id` are the opening post's. It is still listed as one post -- that is how the
operator thinks of it, and six rows per thread would skew every count -- but its numbers
used to be the opening post's alone, and the opening post is usually the hook, so tone,
emotion and engagement all under-read it. Now: (1) `post_kinds.thread_texts` joins the
posts that actually went out (the texts are saved with the first post in
`extra.response.thread.posts`; a thread that stopped part-way counts only what was sent), and
the export sends that as the row's text, so the metrics app's tone, emotion, words, hashtags
and length are the whole thread's. (2) `engagement_service.take_reading` reads *every* sent
post of a thread (`post_kinds.thread_ids`: **`extra.thread.ids`**, rewritten after each
reply -- the copy under `extra.response.thread` only has the first), sums them None-aware
into the snapshot's ordinary columns, and keeps the first post's own numbers in
`snapshot.extra["head"]` with `thread_posts` / `thread_read`. A later post that fails or is
gone is skipped and never costs the first post's reading; a rate limit stops the rest;
`MAX_THREAD_READS` caps the calls. So `PostRow.interactions`, Results, the export and
the curator API's `engagement` are all the *whole thread's* number. **A thread is scored by
that total** in the metrics app (the operator's choice), so threads score higher than single
posts by design. (3) `own_replies()` takes the author's own
replies out of "replies": a platform counts every reply to a post, so each post with a
follow-up in the thread carries one of the author's own, and a link comment the app posted
(`extra.link_comment` starting "ok") is another; the number removed is kept in
`snapshot.extra["own_replies"]`. That assumption comes from how the APIs count and has only
run against fakes; check it on a real account. There is no backfill: past readings are never
overwritten, so a thread read before this change stays first-post-only until "Refresh now"
re-reads the last 30 days.

**A/B tests group posts that are the same idea done differently** (`services/ab_tests.py`,
`app/routes/tests.py`, `/tests`, tables `post_tests` / `post_test_variants` / `post_test_members`,
the operator's design, 2026-11-23). A test changes one thing (`CHANGE_KINDS`) and has versions A, B...;
B is the version *with* the thing (the photo, the link, the new wording), so a pooled "B won" reads
as "the change won". A member is a live platform post (`published_post_id`, so posts made by hand and
found on the account join like any other) or a post still to go out (`scheduled_post_id`, counting with
every platform post it becomes) -- `test_id` sits on the member so the database refuses one post in two
versions. **The comparison is fair by construction** (`compare`): platform by platform only; at one
checkpoint for every post on that platform, day 7 by preference, else the smallest later one they all
have -- never a 30-day reading against a 1-day one; per 1,000 followers on each post's day
(`AccountSnapshot`, the latest on or before it), falling back to raw interactions, and saying so, when
a version has no count; a total across platforms only when every version went to the same ones.
"Interactions" is `EngagementSnapshot.interactions`, the app's one definition (likes, reposts, replies,
quotes; own replies already out), not one of its own. **A test closes itself** in the daily engagement
pass (`close_due`, after the readings) once every version can be compared, keeping that `verdict` so a
later reading cannot change the result; with no comparable reading 45 days after its newest post it
closes without one. The dashboard shows tests closed in the last week; `excluded` ("don't count this
test", with a reason) keeps one out of the dashboard and every total without deleting it. The operator
writes the expected result first (`expectation`). `MAX_RUNNING_PER_PLATFORM` (2) is checked by
`check_room` for tests that schedule new posts. **Add by link** (`find_by_link`) matches a pasted
address against stored posts by `link_keys` / `row_keys` (the address without its query, and id-like
path parts; a Facebook id contributes only its post half, never the Page's, which is in every link),
and otherwise lists the account for a year, adds what it finds as made by hand and reads the post once.
Meta's permalinks and that matching have only run against fakes. A test's own page compares its
versions (one test has to be readable where it is made); **pooling tests into lessons is the metrics
app's** (its `/tests`, from `/api/export/tests`, the whole list each time since tests change), and the
Tests page here only links to it.

**Compose's Make A/B test schedules both versions** (`services/ab_variants.make_pair`,
`posts._create_ab_test`). The operator writes the post *with* the thing tested; it is B, and A is
made without it (photos or a meme, links and their `[link n]` markers, hashtags, the thread joined
into one post, or -- for wording -- the B box's text against the message). Link placement is the one
two-sided case: B puts the link in the text, A where the platform would otherwise (card or comment).
One platform only, never recurring, ordinary posts and threads only. Both versions pass the same
shaping check Compose runs, and a thread test is refused when its words do not fit one post. A gets
its own copies of the photos (`post_edit._copy_upload`): the first to go out deletes its files. The
second goes `ab_gap_hours` later (4 by default, 1-48), and **which goes first alternates**, counted
over earlier button and curator tests, so the second slot's handicap falls on A and B equally.

**Version B's wording can be written by Ollama on the operator's PC** (`services/ollama.py`, the one
client; `services/ab_wording.py`; `OLLAMA_URL` / `OLLAMA_MODEL`, blank hides the button). Asked only
when "Write B for me" is pressed, never on a schedule, so a PC that is off costs nothing until then and
then says so at once (a short connect timeout; `num_predict` always sent, the curator's lesson). The
operator picks a style (`STYLES`) and a model from Ollama's own list (embedding models left out; a model
picked by name is that model or an error, never quietly another). **What must not change is checked in
code** (`ab_wording.problems`): every address, `[link n]` marker, hashtag, @mention and number is still
there and the text fits the platform; one correction round naming what was wrong, then a plain refusal
-- never a silent patch, since the operator approves B. The page fills B's box and nothing is saved
until Schedule; the style and model ride in hidden fields set only when the model wrote B, and become
B's description ("new wording: as a question (written by gemma3:12b)") so tests can be pooled by style.
The app container reaches the PC through `egress`, like the platforms.

## News curator

**The curator lives in DataSpotting/CC-news-curator and runs on the operator's
PC** -- the droplet cannot run Ollama. It shares no code with this app and hands
over approved stories through `app/routes/curator.py`, so this app stays the only
thing that holds platform keys and posts. Its local database also has a
`published_posts` table; it is unrelated to the one here (it tracks a story from
draft to sent). Same name, separate databases.

**`/api/docs`, `/openapi.json` and `POST /logout` need the login.** The docs are
served by two routes in `app/main.py` behind `require_login` (FastAPI's own would
publish the whole route list, curator API included). Logout requires the session
because the cookie is `SameSite=Lax`: another site's form posts without it, and with
no login needed it logged the operator out from a page they merely visited.

**Logins are limited per address and in all** (`LoginThrottle`: `LOGIN_MAX_ATTEMPTS` per
address, `LOGIN_MAX_ATTEMPTS_OVERALL` from everyone, both within `LOGIN_LOCKOUT_SECONDS`).
The per-address limit alone, and nginx's `limit_req`, let a guesser with many addresses go
on for ever against the one password. The cost is that such a guesser can keep the login
shut for everyone while it lasts; a lockout beats a guessed password. **A new password ends
every session**: `_serializer` folds a fingerprint of `ADMIN_PASSWORD_HASH` into the salt,
so a stolen cookie stops working when the password is changed (or `SESSION_SECRET`).

**The curator API is token-only.** `require_curator_token` checks a bearer
`CURATOR_API_TOKEN` with `hmac.compare_digest`; 503 when the token is unset, 401
when wrong. Never the session login, and the login never grants it: the curator
runs unattended on another machine, and its token must not open Settings.

**A hand-off is idempotent through `scheduled_posts.external_ref`, a unique
column.** The curator retries on a timeout with the same key; a JSON lookup in
`options` could not stop two racing requests both inserting, the unique
constraint can. The loser of a race gets the existing row back.

**A scheduled curator post waits here, not on the operator's PC.** The hand-off
carries an optional `scheduled_time` (UTC); the post is registered with the
ordinary one-shot scheduler at that time, so it goes out with the PC off, and a
droplet that was down then is covered by the same `MISFIRE_GRACE_HOURS` rule as any
post. `resolve_time` treats a missing or within-a-minute time as now, refuses one
more than five minutes past (a request for a time must not quietly post at once)
or over a year ahead. `/reschedule` moves a `pending` post and calls `register()`
again, which replaces the job. The text can also be changed on the droplet's edit
page; the status answer's `content` (with `edited_at`) is how the curator learns it.

**A curator post may have no link, and may be a thread.** `link` is optional in the
hand-off: the operator's own summary or commentary on a story is still a `news_link`
post from `news_curator` (so the edit rules, Results and the numbers sent back all
apply) with no `options.link`, and nothing is placed. `thread` (parts),
`auto_thread`, `thread_numbered` and `thread_link` ride in options as on Compose's
posts, read by `content_builder.thread_parts` for `custom_text` and `news_link`
alike. In a thread the link goes on the first post by default -- `thread_posts(lead_cost=)`
keeps room for it where it sits in the text -- or, with `thread_link: "last"`, at
the end of the last post ahead of its tags (`link_placement` "thread_last"): no card
or comment then. Where the post fits in one, `thread_link` changes nothing.
`/platforms` reports `supports_threads`, and every check now returns `thread` per
platform, so the curator can say how many posts it makes.

**A curator summary carries its tone** (`CuratorPost.summary_tone`, kept as
`options.summary_tone`; see Compose's "Summarise this link" above for the shared keys).

**A curator hand-off can be one version of an A/B test** (`CuratorPost.ab`: `ref`, `label`,
`change`, `name`, `description`, `expectation`). Both versions carry the same `ref`, which is the test's
`external_ref`: the first hand-off makes the test (`source = "curator"`, after `check_room`), the second
joins it (a race on the unique ref is caught), and a retried hand-off changes nothing. A version goes to
one platform only (422 otherwise). Filing into the test happens after the post is committed and never
fails it: the post is what matters, and a 5xx would make the curator send it again.

**Curator photos arrive ahead of the post** (`POST /api/curator/media`, one image
per request, stored by `save_upload` in `uploads/` like a Compose photo). The answer
is a `media_id` -- the generated file name -- which the hand-off lists in `images`;
`resolve_images` accepts a bare name only, so no id can reach outside `uploads/`.
Uploading separately keeps the hand-off JSON and its idempotency key as they were: a
retried hand-off names the same files rather than sending them twice. Unknown ids
are a 422 with `unknown_images`, so the curator re-uploads: housekeeping clears
uploads nothing refers to, and a hand-off can come long after the upload. The files
go in `options.image_paths`, where `news_link` already reads Compose photos from,
and are deleted with the post's other media once it has gone out. **A file is never
shared between posts** (`_own_copies`): a media id another post already holds is
copied under a new name, as Duplicate does -- shared, the first post to go out (or
be cancelled) deleted the second's photo. The check judges
photos as a send would, from throwaway public JPEGs under `generated/`
(`curator-check-*`, removed straight after): Threads and Instagram refuse a private
upload path, and the real copies are named after a post that does not exist yet.

**Validation runs the same shaping as a send** (`posting_service.shape_for_platform`),
so a 422 from the API names exactly the platform that would have rejected the post,
with its own character counting. **A platform with no stored credentials is refused
outright when not in DRY_RUN**: `get_adapter` would otherwise stand a dry run in for
it and the curator would record a post that went nowhere.

**Where a link goes is decided per platform at send time, not stored in the text.**
`news_link` keeps the link in `options.link`; `_place_link` either appends it to that
platform's copy of the text, or clears `content.link` so it goes in a first comment.
Facebook and Threads default to the comment (`link_in_comment_default`): Facebook has
tested capping link posts for Pages that do not pay for Meta Verified while links in
comments are uncapped, and both are widely reported to rank link posts down.
Mastodon keeps it in the post (a link always counts 23 there, and Mastodon builds its
own preview from it). **Bluesky puts it in a preview card** (`supports_link_card`,
`PostContent.card_link`): an external embed costs none of the 300 characters, where the
link in the text cost its full length. Bluesky's servers never fetch a link -- the card
is data the poster attaches -- so `bluesky.fetch_link_card` asks Bluesky's own preview
service (`cardyb.bsky.app`, what the app uses when a link is pasted), then the page's
Open Graph tags, then settles for the title alone: a card never fails a post. **The page
and its card image are fetched only from public addresses** (`bluesky._get_public`): redirects
are followed by hand, at most `MAX_CARD_REDIRECTS`, and before each hop `_public` resolves the
host and requires every address to be global, on port 80 or 443. The link comes from a news
story and the image address from that page, and the image is uploaded to Bluesky -- unchecked,
a page could point the app at the router, the home network or another container and have the
answer posted. (A DNS answer that changes between the check and httpx's own lookup is not
covered; pinning the address would need a transport of its own.) Tests swap
`bluesky.resolve_addresses`. A Bluesky
post carries photos *or* a card, so with photos the link goes in the first reply
(`add_link_comment`). This applies to Compose posts too. A per-post `link_placement`
option (`post`, `comment`, `card`) overrides, falling back to what the platform can do.
This rests on industry reports, not documentation -- hence an option, not a rule.

**Links are placed with markers, and a thread is never broken by a link comment**
(`posting_service.shape_for_platform`, the operator's rules). A post carries
`PostContent.links` (`options.link` first, then `options.links`; Compose and the edit
page have a Links box, the curator sends `links`), and the text says where each goes
with `[link 1]`, `[link 2]`... (`[link]` is the first; `LINK_MARKER`). A marker's
address goes exactly there; link 1 without one goes where the platform puts a link
(card, first comment, text), and further unmarked links close the post. **Link 1
keeps its card** even when typed into the text -- the operator wants the cards. In a
thread the first comment is never used: posted as a reply to the first post it landed
between the thread's posts (seen on Threads), so an unmarked link that would go there
closes the thread instead (`split_thread(end=...)`, which splits the last post again
rather than leave a link alone in a post). `no_link_in_first_post` (Threads) refuses
a marker that lands in a thread's first post -- a PlatformError from shaping, which
Check and Compose report and a send logs as that platform's failure; one Threads post
sends its links in the first comment as before, markers taken out of its text.
**Bluesky shows every address as a short label** (`bluesky.short_label`, 30 characters,
as Bluesky's own app does) and counts it at that length; the facet keeps the address.

**The first post keeps room for its link.** `split_thread(lead_cost=)` is the room the
first link takes on the first post; closing links, the tag line and a part's own tags
are fitted against `room - lead_cost` on that post (`room_at`). When the whole thread
was one post they used the full limit, the post stayed one, and the link then took it
over -- 470 + 25 + 25 on Mastodon's 500, refused at send time.

**No post is ever only hashtags.** `split_thread` puts a thread's tags on its last post
as far as they fit and leaves the rest off, like `_fit_tags` on one post; Bluesky once
posted a reply of nothing but tags. What is left off is `Shaped.warnings`, shown by
Check, the curator, and Compose's "created" message.

**`_place_link` runs before `_fit_tags`.** The adapters used to append the link
themselves, *after* tags were fitted, so a Bluesky post with its tags could overflow
300 by the length of the URL. Placing it first means the tag fitting and
`published_posts.text_sent` both see the real text.

**The link comment is posted after the success is committed, and never fails the
post.** The post is live by then and the `post_log` row is what stops a re-attempt
from posting it twice; a failure or a crash while commenting may cost the comment,
never duplicate the post. The outcome (`ok: <id>` / `failed: …`) is added to the log
row's `response_json` and to `published_posts.extra["link_comment"]`, and the curator
shows a failure so the operator can add the link by hand. The comment needs
`pages_manage_engagement` (Facebook) and `threads_manage_replies` (Threads); Facebook's
Test connection warns when the token lacks it. Unverified against real accounts,
like the rest of Meta.

**Compose opens ready-made from the curator** (`?text=&link=&words=&credit=&open=meme|card`,
`posts.curator_prefill`). The curator runs on another machine this app cannot call, and
the meme and quote card makers are browser code, so its "Make a meme / quote card" button
is a link into Compose: the message and Links box are filled, and `open` opens the dialog
at once with `words` (and `credit` as the card's attribution) in it, only where nothing is
typed. It is a GET that only fills a form; the link is kept only if it is an http(s)
address, everything is length-bounded, and the script values go through `tojson`.
With `return=1` **and** `CURATOR_ORIGIN` set, a finished meme or card is `postMessage`d
to the opener (the curator's draft) and the window closes, instead of joining a post here
(`deliver()` in `compose.html`). The target origin comes from settings, never from the
address, so a link cannot name where a picture is sent; with no opener it falls back to
adding the picture to the post.

## Metrics export

**The export is a contract the metrics app's dashboard relies on: add fields freely, never rename
or remove one without changing the metrics app in the same change.** Since the analysis moved there
(the operator's decision, 2026-11-01: each app one job -- this one posts, reads each post's numbers
and reports posting problems; the metrics app analyses), it reads `kind_label` and each reading's
`reach` from here too. This app's own Analytics page, weekly digest and emotion word list were removed on
2026-11-05; the header links to the metrics app (`METRICS_URL`) and the curator
(`CURATOR_ORIGIN`).

**The metrics app pulls from `/api/export/*`; this app never calls it**
(`app/routes/export.py`, DataSpotting/CC-CypherMetrics, the operator's choice over a push:
no outbound client, retry queue or second place to look when a hand-off is lost here).
`METRICS_API_TOKEN` is its own bearer token (`require_metrics_token`), refused at startup
if equal to `CURATOR_API_TOKEN`, so neither app's token opens the other's routes; it is
503 until set, like the curator's. Read-only. `/posts`, `/engagement` and `/followers` page by
`after_id` and answer `{items, next_after_id, more}`. Engagement readings are append-only,
so an id cursor sees each once. `published_posts` rows are not (a post later turns
`removed`) and a follower day is replaced in place under the same id, so `/posts` takes
`since` (posted on or after) and `/followers` takes `since` (a day) for the caller to re-read
a recent window. Times are UTC with an explicit `+00:00`. A NULL number means the platform
does not report it, never zero. A thread is one post with its whole text and the readings'
`thread_posts`, `thread_read`, `own_replies` and `head` (the first post's own numbers), as
`engagement_service.take_reading` stores them. (It is `/api/export` because `/api/metrics/*`
was the old Analytics page's own routes.)

**Links and card layout ride on each post** (`link_count`, `link_placement`, `card_layout`).
`_published_row` writes `extra.links` (always, 0 included) and `extra.link_placement` (post /
comment / card / inline / thread_last, where the first link went on that platform) at send time
since 2026-11-05. For an older row the export works the count out from its post's
`options.link` / `options.links`, else from the URLs in `text_sent`, and the placement is None:
it was never recorded and is not guessed. `card_layout` is `extra.card.layout`. `news_source`
(2026-11-09) is the outlet a curator post credits (`options.news.source`), None for any other post; the
rest of a news post's story (your rating, the outlet's rating, the score) the metrics app pulls from the
curator itself, joined on `scheduled_post_id`. `link_urls` is every
address the post linked to (its options' links, then URLs in its text), which the metrics app reads
for YouTube videos the posts shared.

## Adding a platform

One module in `services/platforms/` subclassing `PlatformAdapter`, then one
line in `ADAPTERS` in `registry.py`. Secrets map onto the fixed credential
columns via `_SECRET_COLUMNS` — give each secret its own column or the second
will overwrite the first. `_check_secret_columns()` runs at import and
raises on a secret with no mapping, two secrets sharing a column, or a
column that does not exist, so that mistake is a startup error rather than a
credential that mysteriously does not work. The Settings form, Compose checkboxes, scheduler and
logging all derive from the adapter class.

## Known gaps

- Video is unbuilt on purpose: Whisper and FFmpeg belong on a local machine,
  not the droplet. `content_builder` returns a clear `ContentUnavailable`. The
  operator wants the encoder as a third app of its own, handing finished videos
  to this one; the plan is `docs/handoff-video-encoder.md`.
- Single operator, one password. No multi-user model.
