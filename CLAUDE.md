# Notes for future sessions

CC-Hub is the operator's posting app, news curator and metrics app merged into one. The plan,
with the operator's decisions and the phases, is `docs/hub-plan.md`: read it before changing
anything structural. Each part's own notes are still in `docs/<part>/CLAUDE.md` and still hold
for that part (the reasons behind its decisions are all there). Read the relevant one before
touching a part, mapping its paths with the table below.

## Where this stands

**Phases 1 to 3 are done: one repository, one database, one process.** All three parts are
on PostgreSQL (posting in `public`, the curator's tables prefixed `curator_`, metrics in a
schema of its own, `metrics`; Alembic owns all three), run as one app (`uvicorn hub.main:app`)
behind one login, and read one `.env`. **Phase 4 is done** (the operator's "Continue",
2026-12-06): the parts call each other directly, with no HTTP, addresses or tokens between them
("Direct calls (phase 4)" below). Left for later, as the plan says: metrics querying posting's and
the curator's tables directly instead of copying them daily (its "4b"). **Phase 5 is done**
("One copy of each" below). **Phase 6 is prepared**: the deployment (`deploy/docker/`), the
import of the old data (`scripts/import_legacy.py`), backups and the cutover runbook
(`docs/cutover.md`), each run end to end in Docker here on fake data. The cutover itself --
stopping the old stacks, the R2 bucket, removing the tunnel hostname -- is the operator's.

**The original repositories are never touched**: DataSpotting/CC-SocialPosting,
CC-NewsCurator, CC-CypherMetrics and CC-CyWebsite (the operator's rule). CC-Hub was built from
fresh clones whose histories `git filter-repo` rewrote so each file has always been at its new
path, so `git log` and blame follow every file back through all three. CC-NewsCurator carries
on as the standalone SQLite/Windows edition (the one to package as an .exe for other people),
and keeps the page reader (`pagereader/`), which runs on the PC; CC-Hub only calls it.

## Layout

| Here | Was |
|---|---|
| `hub/posting/` | CC-SocialPosting `app/` |
| `hub/posting/services/` | CC-SocialPosting `services/` |
| `hub/posting/templates/`, `hub/posting/static/` | CC-SocialPosting `templates/`, `static/` |
| `migrations/`, `alembic.ini` | CC-SocialPosting's Alembic chain, which becomes the hub's |
| `hub/curator/` | CC-NewsCurator `curator/` |
| `hub/metrics/` | CC-CypherMetrics `cypher_metrics/` (its MySQL `migrations/` are in `legacy/metrics/migrations/`) |
| `hub/main.py`, `hub/core/` | new: the hub's one app, and what the parts share (so far the mount prefix and the guard) |
| `tests/hub/` | new: the hub as a whole |
| `tests/{posting,curator,metrics}/` | each app's tests (`curator/tests/` for the curator) |
| `scripts/{posting,metrics}/` | each app's `scripts/` |
| `docs/{posting,curator,metrics}/` | each app's `docs/`, README and CLAUDE.md |
| `legacy/{posting,curator,metrics}/` | each app's deploy files and project config, for reference until the hub's own deployment replaces them |

Imports follow: `app.X` became `hub.posting.X`, `services.X` became `hub.posting.services.X`,
`curator.X` became `hub.curator.X` (its tests `tests.curator.X`), and `cypher_metrics.X` became
`hub.metrics.X`. `"app.bsky..."` (Bluesky's API) was deliberately left alone.

Path anchors that moved with the code:
- `hub/posting/config.py`: `PROJECT_ROOT` is still the repository root (`.env` and `media/`
  live there, as before). Templates, static files and fonts are under `PACKAGE_DIR`, the posting
  package.
- `hub/metrics/schema.py`: `SQL_DIR` is `migrations/sql/` at the repository root.
- Scripts in `scripts/<part>/` put the repository root on `sys.path` (`parents[2]`).
- All three read the one `.env` at the repository root (`PROJECT_ROOT`). The curator still
  finds `data/` (photos and rating files), templates and static files from its own package
  folder (`CURATOR_ROOT`, `hub/curator/`). One `DATABASE_URL` for all three.

## Environment

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt ruff==0.17.6
.venv/bin/python -m pytest tests/curator      # needs PostgreSQL, as posting does
.venv/bin/python -m pytest tests/metrics      # needs PostgreSQL too
.venv/bin/python -m pytest tests/posting      # needs PostgreSQL on 127.0.0.1:5433, user hub/devpass
.venv/bin/python -m pytest tests/hub          # the hub as one app; no database of its own
.venv/bin/python -m pytest                    # all four, in one run
LEGACY_MYSQL_TEST_URL=mysql://user@127.0.0.1:3307/db .venv/bin/python -m pytest tests/hub/test_legacy_import.py  # the import against a scratch MySQL database, which it empties (password: LEGACY_MYSQL_PASSWORD); skipped without
.venv/bin/ruff check hub/posting hub/curator hub/core hub/main.py scripts/posting tests/curator tests/hub migrations
.venv/bin/alembic upgrade head && .venv/bin/uvicorn hub.main:app --port 8080   # the hub, with .env filled in
```

Each part's suite has its own `conftest.py` and database; they also run together.

The posting suite creates and drops `hub_posting_test` itself (`TEST_DB_NAME`), with the
`citext`, `unaccent` and `vector` extensions, and the curator's `hub_curator_test`
(`CURATOR_TEST_DB_NAME`) and the metrics suite's `hub_metrics_test` (`METRICS_TEST_DB_NAME`),
on the server `DATABASE_URL` names (default
`postgresql+asyncpg://hub:devpass@127.0.0.1:5433/hub`). The role must be allowed to create
databases and extensions. Production will be `pgvector/pgvector:pg17`; Claude's cloud container
had PostgreSQL 16 plus `postgresql-16-pgvector`, and posting uses nothing that differs between
the two. A scratch server there:

```bash
P=/usr/lib/postgresql/16/bin; D=/var/lib/postgresql-hubtest/data
mkdir -p $D && chown -R postgres: /var/lib/postgresql-hubtest
su postgres -c "$P/initdb -D $D -U hub --auth=trust"      # once
su postgres -c "$P/pg_ctl -D $D -l /var/lib/postgresql-hubtest/log -o '-p 5433 -k /tmp -c listen_addresses=127.0.0.1' start"
```

**Test results when the repository was assembled (2026-12-06; Python 3.13, MySQL 8.0.46):**
- Posting: 1,548 passed on MySQL; after the move, 1,552 on PostgreSQL 16.15 (the four new ones
  pin the MySQL behaviours listed below).
- Curator: 688 passed on SQLite; 675 on PostgreSQL (the 15 tests of the SQLite in-place schema
  upgrade went with it, and two new ones pin SQLite behaviours listed below).
- Metrics: 209 passed and 6 failed on MySQL, and the same 6 failed in the untouched
  CC-CypherMetrics. On PostgreSQL all 221 pass (the eight tests of the MySQL migration runner
  became fourteen schema tests in `test_schema.py`). The six were fixed on the way:
  - Four page tests counted `?period=28` back from the real date while the seed's days end
    on 2026-10-30, so the window had gone empty. The `site` fixture now pins the pages' clock
    (`web.app.now_utc`) to the seed's `NOW`; `test_comments` dates its comments by it too.
  - The two "refused row" tests send `10 ** 30`. asyncmy raised a bare `OverflowError` the
    puller did not catch; asyncpg's refusal arrives as a `DBAPIError`, which it does.

**Ruff:** pinned to 0.17.6, the version both the posting app and the curator passed with
before the merge (0.8.6 flags code they had considered clean). The command above covers
what was linted before the merge, and it passes. `hub/metrics`, `scripts/metrics`,
`tests/metrics` and `tests/posting` were never linted with these rules and still have findings,
which predate the merge; clean them in a commit of their own, not mixed into a structural change.

**Dependencies:** exact pins (`requirements.txt`), as the posting app always had, since the hub
is one server deployment. The curator's and metrics app's ranges are kept in
`legacy/*/requirements.txt`. pydantic and SQLAlchemy were raised to the floors the curator and
metrics app needed (2.12, 2.0.41). SQLAlchemy stays on 2.0, because 2.1 changes the API.
`aiosqlite` is held at 0.17.0 because the Reddit library (asyncpraw 7.8.1) requires it and caps
it there; nothing in the hub uses it since the curator left SQLite. asyncpraw 8 drops the cap,
but it is a major upgrade of the Reddit code, so it gets a change of its own.

## Posting on PostgreSQL (phase 2a)

`docs/posting/CLAUDE.md` still describes MySQL in places; where it does, this wins. Each
MySQL behaviour the app relied on was kept, and the new tests that pin them are named:
- **The scheduler's lock** is a session-level advisory lock, `pg_try_advisory_lock(LOCK_CLASS_KEY,
  hashtext(name))`, on one connection kept for the life of the process (`_acquire_lock`), with
  `idle_session_timeout = 0` on it in place of MySQL's `wait_timeout`. `_verify_lock` asks
  `pg_locks` whether this backend still holds it and re-takes it if not, exactly as before. The
  reasons in the posting notes ("Only the process holding the MySQL advisory lock reclaims",
  "The lock session sets its own `wait_timeout`") all still apply.
- **Author names compare without regard to case** (`authors.name` is CITEXT, with a CHECK for the
  old 255 limit), as MySQL's collation did: a quote for "albert einstein" goes to "Albert
  Einstein". The CSV import looks existing authors up case-folded for the same reason.
- **Quote search ignores case and accents** (`unaccent(...) ILIKE unaccent(...)`), as
  `utf8mb4_unicode_ci` did. The typographic folding is unchanged.
- **Never-posted quotes sort last** under Quotes' "Recently posted" (`nulls_last()`): PostgreSQL
  puts NULLs first in a descending sort, MySQL last. Every other sort on a nullable column was
  checked; the rotation already ordered `last_posted IS NULL` explicitly.
- **JSON is JSONB**, which re-orders object keys (shorter first) as MySQL's JSON did; the curator
  route's photo check uses JSONB containment (`.contains([...])`) for `JSON_CONTAINS`.
- **The six enums are VARCHAR with a CHECK** (`native_enum=False, create_constraint=True`), so a
  new value is a migration that rewrites one constraint, never `ALTER TYPE`.
- **Row locks name the post** (`with_for_update(of=ScheduledPost)`): its quote and video are
  joined in, and PostgreSQL will not lock the nullable side of an outer join.
- **The session's time zone is UTC** (`database.py`, `server_settings`), so `CURRENT_TIMESTAMP`
  defaults stay naive UTC like every other datetime.
- `ON DUPLICATE KEY UPDATE` is `ON CONFLICT ... DO UPDATE` (comments), `RAND()` is `random()`.
  FULLTEXT on quotes is gone; the search never used it.
- **Isolation**: PostgreSQL's READ COMMITTED takes a fresh view per statement, so the send's
  "commit to refresh" in `execute_post` is no longer needed; it stays, harmless, so the rotation
  is right at any isolation level.
- **Alembic starts again** from one baseline, `migrations/versions/0001_pg_baseline.py`, generated
  from the models; it also creates the three extensions. The MySQL chain is kept in
  `legacy/posting/migrations/` for reference. Data arrives by import (phase 6), not by replaying
  migrations. `scripts/posting/init_db.py` creates the extensions too, and stamps the baseline.
- **Tests** clean up with one `TRUNCATE ... CASCADE` (transactional here; MySQL's was DDL).
  Ids are not restarted: the in-memory scheduler keeps jobs named by post id across tests, and a
  reused id found another test's job.

## The curator on PostgreSQL (phase 2b)

`docs/curator/CLAUDE.md` describes the SQLite edition (CC-NewsCurator); where it disagrees,
this wins.
- **Tables are prefixed `curator_`** (`curator_articles`, `curator_published_posts`, ...), and
  so are their index and constraint names; the classes are unchanged. Raw SQL must use the
  prefixed names.
- **Alembic owns the schema** (`migrations/versions/0002_curator.py`; `migrations/env.py`
  compares against both parts' metadata). `database.init_db` only checks the tables exist and
  says to run `alembic upgrade head`: making them itself would leave Alembic tables it did not
  make. Gone with SQLite: `_upgrade_schema` (columns added in place at start-up), `drop_retired`
  and `DROPPED_COLUMNS`/`DROPPED_TABLES` (with their backup), WAL and the pragmas,
  `CURATOR_DB_PATH`. A schema change is now an Alembic migration, as in the posting app.
- **JSON is JSONB**, `none_as_null` kept where it was. Embeddings are pgvector columns (phase 5,
  below).
- **SQLite behaviours kept:** `LIKE` ignored case, so the column searches that used `.contains`
  use `.icontains` (Ratings page, `ratings find`; `articles.parse_search` already used ILIKE).
  NULLs sorted last when descending and first when ascending, so the nullable sorts say so
  (`published_at`, `for_you`, `for_you_best`, `approved_at`, `Trend.rank`; test in
  `test_features.py`).
- **Lengths are enforced now.** SQLite stored any length in a `VARCHAR(n)`; PostgreSQL refuses
  it. The curator already trims what it takes from feeds, searches, trend boards, email and
  forms; the MBFC import now trims each field to its column too (`ratings/store._fitted`),
  so one odd record cannot fail a yearly import.
- **Tests**: one database for the run, `TRUNCATE ... RESTART IDENTITY` before each test (ids
  from 1, as a fresh SQLite file gave), and first any other connection to it is ended: a test
  that leaves one open in a transaction otherwise blocks the next test's TRUNCATE for ever.

## Metrics on PostgreSQL (phase 2b)

`docs/metrics/CLAUDE.md` describes MySQL; where it disagrees, this wins.
- **Its tables are in the schema `metrics`, not prefixed `metrics_`** (a change from the plan
  below). The metrics app writes all its SQL by hand, a few hundred queries; with
  `search_path = metrics, public` on its connections (`hub/metrics/db.py`) they keep their
  table names, and cannot meet a posting or curator table of the same name. `public` stays
  in the path for the extensions: citext's comparison operators are found through it, and
  without them a citext column compares as plain text.
- **Alembic owns them**, as it does the others. `migrations/versions/0003_metrics.py` runs
  `migrations/sql/0003_metrics.sql`: the schema the 17 MySQL migrations had built, and the rows
  they seeded (the ten sources and four shows, with their ids). A later change is a new SQL
  file named `*_metrics*.sql` and a new revision that runs it; the tests build each test's
  schema from every such file in order (`schema.create`), and a test checks that each file is
  named by a revision. Alembic's autogenerate does not look at schemas other than `public`,
  so `alembic check` ignores these tables, which have no models. The process no longer
  migrates at start-up: `run.serve` checks the tables are there and says to run
  `alembic upgrade head` if not (`schema.check`). `hub/metrics/migrate.py`, pymysql and
  asyncmy are gone; the MySQL chain is in `legacy/metrics/migrations/`.
- **Settings**: `DATABASE_URL` (the hub's one database) replaces the five `METRICS_DB_*`
  settings; `METRICS_DB_SCHEMA` (default `metrics`) exists so the tests can give each test
  its own schema, and must be a plain lower-case name, since it goes into SQL as one.
- **Types**, as written in the SQL file's header: UNSIGNED counts keep refusing a negative
  with a CHECK; the 0/1 flags stay smallint, as the queries compare them with 0 and 1;
  `datetime` is `timestamp(0)`, so whole seconds are kept as MySQL kept them; the case-exact
  (`utf8mb4_bin`) ids are plain varchar, PostgreSQL's default; and the columns whose sameness
  MySQL's case-insensitive collation decided are citext: show names, YouTube search terms,
  traffic sources and referrers (both added up on conflict, so "Union Strike" and "union
  strike" stay one row), rating reasons and sentiment labels. Each is pinned in
  `test_schema.py`.
- **SQL**: `ON DUPLICATE KEY UPDATE` is `ON CONFLICT (<the unique key>) DO UPDATE`. MySQL's
  fired on any unique key, so each statement names the one its row can meet; `item_snapshot`
  has two (`source_ref` for point readings, `(content_item_id, reading_date)` for daily rows).
  A column of the existing row in the update is qualified with its table
  (`pull_cursor.after_id`), or PostgreSQL calls it ambiguous. "Insert unless there"
  (`fetched_at = fetched_at`, `INSERT IGNORE`) is `ON CONFLICT DO NOTHING`; `lastrowid` is
  `RETURNING id`; the multi-table `DELETE`/`UPDATE ... JOIN` are `USING`/`FROM`;
  `DATE_ADD(..., INTERVAL 28 DAY)` is date arithmetic and `SUBSTRING_INDEX` is `split_part`.
  The nullable sorts keep MySQL's NULL order (`NULLS LAST` descending, `NULLS FIRST`
  ascending). The one division already used `NULLIF` on its divisor.
- **asyncpg binds a date only from a `date`**: MySQL read the text `'2026-10-27'` by the
  column's type, asyncpg refuses it. Days that arrive as text (YouTube Analytics' `day`, the
  posting app's follower `day`) are parsed with `date.fromisoformat` before they are bound.
- **Tests**: one database for the run, a schema per test (nothing to clean between tests).
  The seed scripts and schema tests were written for pymysql's cursor; `tests/metrics/syncdb.py`
  keeps that shape over asyncpg, in a thread of its own so it works inside an async test.

## One process (phase 3)

**`hub/main.py` is the app**: a Starlette root that mounts the curator at `/curator`, the
metrics dashboard at `/metrics`, and posting at the root (a `Mount("")`, last, so it takes
every address the others do not; the plan's `/posting/` prefix is not done yet, so the posting
app's many absolute addresses and the curator's links into Compose are unchanged).

- **Mounted, not made into routers** (the plan said routers). Each part keeps its own
  middleware, error handlers, static files and Jinja environment, and its tests still run it
  on its own at `/`. Routers would have put the curator's middleware on posting's pages.
- **A part's addresses carry its prefix through `hub/core/mount.py`.** Starlette puts the
  prefix in the request's `root_path`; `RootPathMiddleware` (outermost in each part) keeps it
  in a context variable. Templates write `{{ ROOT() }}/sources`; `static_url`, the redirect
  helpers (`_redirect`, metrics' `redirect`), metrics' `make_link` and the curator's one fetch
  (`document.body.dataset.root`) go through `mount.url`, which leaves alone an address that
  already carries the prefix (a `next` field filled in from the page's own address). A form's
  hidden `back`/`next` values are written without it and get it when redirected to. Checks on
  the path inside a part use `mount.route_path`, because `request.url.path` includes the
  prefix. On its own the prefix is "" and every address is as before. `tests/*/test_mounted.py`
  check that a mounted page links only inside its prefix.
- **One lifespan.** Starlette runs no mounted app's lifespan, so the hub's runs posting's
  (scheduler, advisory lock, reclaim), then the curator's (its scheduler), then starts the
  metrics pull loop (`hub.metrics.run.serve`) as a task, having checked its tables first so
  missing ones stop the hub as they stopped the metrics container. Shutdown is the reverse;
  a loop that dies is logged, never a reason to stop posting.
- **No part calls another over HTTP** (phase 4, below): the hand-off, the meme popup and the
  metrics pull need no addresses or tokens.
- **Header links.** Metrics' `POSTING_APP_URL` defaults to `/` and `CURATOR_APP_URL` to
  `/curator`; `_header_link` keeps posting's root as "" (a link), None hides one. The curator
  and posting read `METRICS_URL=/metrics`.

**One settings file** (`.env` at the root, `.env.example`): each part's settings class reads
it, each key once. Where two parts named one thing differently, the hub's name wins and the old
one still works: posting's A/B wording and meme ideas use `DRAFT_MODEL`, else `OLLAMA_MODEL`
(`settings.writing_model`), as the curator's drafts do. Settings that only the HTTP calls
between the parts needed are gone (`METRICS_API_TOKEN`, `CURATOR_API_TOKEN`, `CURATOR_ORIGIN`,
`DROPLET_URL` and the rest); every class ignores unknown names, so an old `.env` that still has
them loads. `tests/hub/test_settings.py` pins both.

**One login and one guard** (`hub/core/guard.py`, `HubGuard`, outermost in the hub):
- **Posting's login is the hub's**: Argon2 `ADMIN_PASSWORD_HASH`, its throttle, its
  `smp_session` cookie. The guard asks it for `/curator/...` and `/metrics/...`: a page without
  it goes to posting's `/login?next=` (which returns there), a POST or a part's `/api/` call
  gets a 401. Open: each part's `/healthz` and `/static/`. Posting still guards its own routes itself, as before. The
  curator's and the metrics app's own logins are gone: `auth.py`, the login pages,
  `CURATOR_PASSWORD_HASH`/`SESSION_SECRET`, `METRICS_PASSWORD_HASH`/`SESSION_SECRET`,
  `curator hash-password`, `curator serve`, `python -m hub.metrics.web`, and
  `scripts/metrics/dashboard_setup.py` (`scripts/posting/gen_secrets.py` makes
  `METRICS_SECRET_KEY` now). Their Log out buttons post to posting's `/logout`, shown only when
  mounted. Metrics keeps its security headers (CSP and the rest).
- **Hosts and origins for the whole hub**: only `localhost`/`127.0.0.1`/`::1` or an entry of
  `ALLOWED_HOSTS`, matched whole with its port (the curator's DNS-rebinding guard; it replaces
  `CURATOR_ALLOWED_HOSTS` and `METRICS_ALLOWED_HOSTS`); an unsafe method whose Origin or Referer
  names another host:port is refused. Posting gains both: behind Cloudflare it had only
  SameSite cookies and nginx. The hub's calls to itself send neither header and use 127.0.0.1.
- **The session cookie is Secure only over https**, read from the request (it followed
  `PUBLIC_BASE_URL` before, `cookies_secure` is gone): the hub is plain http on the home
  network and WireGuard, and a Secure cookie would never come back.

**Tests after phase 3** (one run of all four, PostgreSQL 16): posting 1,552, curator 656,
metrics 231, hub 34, all passing. The curator lost the tests of its own login, host check,
`hash-password` and export exception (19 in all) and gained 5 of its pages under the prefix;
metrics lost its 6 login and setup-script tests and gained 17 mounted-page tests. Every case
of a removed host or cross-site test is in `tests/hub/test_guard.py`, against the hub. A
uvicorn run against a migrated scratch database checked the same by hand: one login, then
every part answers, and a wrong Host or a cross-site POST gets a 403.

**Fixed on the way:** the metrics app put a message after an `#anchor` (`/admin#keys?error=`),
so the page never showed it; its header hid the Posting link once posting was at "/".

## Direct calls (phase 4)

**The curator hands posts to posting in the process** (`hub/curator/handoff.py` ->
`hub/posting/services/curator_handoff.py`). What was `/api/curator/*` (six routes, posting's
`routes/curator.py`) is now posting functions -- `platforms`, `hand_over` (check, or store and
schedule), `store_photo`, `statuses`, `reschedule`, `cancel` -- each taking a posting session.
The curator's `PostingClient` (was `DropletClient`, in `droplet.py`) keeps the old method names
and answers, so `hub/curator/posting.py` changed little; its `LocalPosting` opens a posting
session per call through `hub.posting.database.SessionLocal` (read at call time, so posting's
tests can rebind it). Gone: the routes, `CURATOR_API_TOKEN` (both sides, and posting's check that
it differs from `METRICS_API_TOKEN`), `DROPLET_URL`, `DROPLET_WAKE_SECONDS` and the wake-and-wait,
`DROPLET_TIMEOUT_SECONDS`, `posting_configured` and the "Posting is not set up" refusals -- posting
is always there now, so the sync stage and the page's rules refresh always run.
- **Kept on purpose:** the idempotency key (`scheduled_posts.external_ref`, unique). The two parts
  still have their own sessions, so the curator's row and posting's are two commits, not one
  transaction (the plan said one): a send interrupted between them is sent again under the same
  key and answered with the first post. Making them one transaction would need the curator to run
  on posting's session, which phase 5's shared models make possible.
- **Errors**: posting raises `HandoffRefused` (`kind` invalid / conflict / not_found, what the API
  answered 422 / 409 / 404), with each platform's verdict and any `unknown_images`; the client
  turns it into `PostingRejected` (back to draft, with the reasons). Anything else posting raises
  -- its database down, a bug -- becomes `PostingUnavailable`, and the post waits as `approved`
  with "Waiting for posting: <the error>", retried by the next sync, as an unreachable droplet was.
- **Photos are still copied, not shared**: `store_photo` copies the curator's file into posting's
  uploads under a new name, checked as an upload is (type, size, decodable), and the media id is
  kept on the curator's post as before, so retries do not copy twice and the "posting cleared it,
  store it again" path is unchanged. Posting deletes its copy after the send; the curator keeps
  its own.
- **Tests**: posting's `tests/posting/test_curator.py` drives the functions through a small
  `Handoff` helper that names outcomes by the old status codes, so the cases read as before, plus
  one test of the curator's own client against the real functions. In the curator's tests
  `FakeDroplet` (`tests/curator/fakes.py`) is an in-process fake of `LocalPosting` that raises
  posting's real `HandoffRefused`; an autouse fixture puts it in place of `LocalPosting`
  everywhere, so no curator test can reach posting's database, and the `web` fixture waits for
  background sends before the next test truncates the tables. `calls` records `hand_over`,
  `validate`, `store_photo`, `statuses`, `reschedule <id>`, `cancel <id>` and `sleep <s>`.

**Metrics reads posting's and the curator's data in the process** (`hub/metrics/posting_client.py`
-> `hub/posting/services/export.py`, `hub/metrics/curator_client.py` -> `hub/curator/export.py`).
The two exports were routes (`/api/export/*`) behind `METRICS_API_TOKEN`; their page builders are
now functions -- posting's `export.page(db, stream, after_id=, since=, limit=)` for posts,
engagement, followers, comments and tests, the curator's `export.posts_page(db, after_id=, limit=)`
-- returning the same `{items, next_after_id, more}` pages. The clients keep their names and
`pages()` and open a session of the part's own per page (posting's `database.SessionLocal`, the
curator's `database.sessionmaker()`, both read at call time), so the pullers, the metrics tables and
the daily copy are unchanged: the plan's "4a". `since` still arrives as the ISO text the puller
always sent. Any failure reading a page becomes `PostingError` / `CuratorError`, which stops that
stream with its reason as an unreachable app did. Gone: the routes and `ping`, `METRICS_API_TOKEN`
in all three parts (posting's `require_metrics_token` and `_check_bearer`, the curator's token
check and `serve_problems`, whose only check was that `EMAIL_FEED_TOKEN` differed from it), the
hub's open path for the curator's export, metrics' `POSTING_URL`, `CURATOR_URL`, their tokens and
timeouts, the admin page's two token forms and checks (a token still saved in `app_secret` under
those names is ignored), and the puller's "older posting app answers 404" branches, which cannot
happen in one process. Posting and the curator are always pulled now (they were off without a
token); `python -m hub.metrics.pull` reads them from the database with the hub's `.env` and needs no
running hub. Tests: each part's export tests call the function, the metrics fakes are in-process
sources (`FakePosting.page`, `FakeCurator.page`, with `down` for a database that cannot be read),
and one test in each part runs the metrics client against the real export. Checked by hand on a
smoke database: the pull CLI stored the post a curator story had become, joined to its story.
All 2,451 tests pass (10 fewer: the token, route and older-app cases).

**The meme and quote card popup is same-origin** (`hub/core/mount.py`: `POSTING_PREFIX` "",
`CURATOR_PREFIX` "/curator", `METRICS_PREFIX` "/metrics", the hub's own mount points, now read by
the parts too). A draft's "Make a meme / quote card" opens posting's Compose at
`/compose?...&return=1` (`handoff.compose_url`, no settings); Compose, when `return=1` and it has an
opener, `postMessage`s the finished picture to `window.location.origin`, and the curator's
`posts.js` accepts a message only from the popup it opened and from its own origin. One site, so
the target is fixed by the page itself and no address can name where a picture goes -- the reason
`CURATOR_ORIGIN` was a setting is gone, and so are it, `DROPLET_PUBLIC_URL`, `droplet_origin` and
the `#maker-config` element. Posting's header links to the curator through `CURATOR_PREFIX`; the
curator's links to posting always and to metrics when `METRICS_URL` is set. The plan said "a
dialog on the draft page"; the popup was kept because the makers are posting's pages and scripts,
and moving them is phase 5's deduplication. Checked in Chromium: a picture delivered in the popup
lands in the draft's photos.

## One copy of each (phase 5)

Done 2026-12-06 (the operator's "go until done"). What the parts had twice is in `hub/core`;
each part keeps a thin module of its own with its settings and wording, re-exporting the core's
names so its callers and tests changed little. A test patches the core module, not the binding:
`monkeypatch.setattr(netguard, "resolve_addresses", ...)`, `core_reader.judge(...)`.

| `hub/core/` | Was | Each part keeps |
|---|---|---|
| `tones.py` | `curator/tones.py`, posting's `summary_tones.py` | nothing: both import it |
| `timeutils.py` | both `timeutils.py` | its `timeutils` passing its own zone; both display formats |
| `netguard.py` | `fulltext.is_public`, Bluesky's `_public` | -- |
| `pagereader.py` | `curator/pcreader.py`, posting's `page_reader.py` | its `READER_*` settings |
| `article_text.py` | `fulltext.py`'s reading, posting's `article_text.py`, both Google News decoders | its wording (`COMPOSE` / `DRAFT`): the Link box vs "try a gift link" |
| `ollama.py` | the curator's client in `scoring.py`, posting's `services/ollama.py` | posting: `chat_json` and its one `OllamaUnavailable` |
| `threads.py` | `curator/threads.py`'s parser, posting's `thread_marks.py` | the curator: thread settings and `[link n]` checks |
| `ab_wording.py` | `curator/ab.py`'s rewrite, posting's `ab_wording.py` | the limit, length counting and refusal wording |
| `vector.py` | -- (new) | -- |

- **The Ollama client is the curator's**, as decided: posting's buttons now get its short connect
  timeout, `num_predict` on every call and a context window sized to the prompt
  (`fit_context`). Posting's `OLLAMA_CONNECT_SECONDS` went with its client.
- **`@tags` are cleaned to letters, digits and underscores in both parts** (posting's rule; the
  curator had kept what was typed).
- **One `image_drop.js`**, posting's, with a `scope` option: the curator's draft page has one form
  per draft, so its paste listener goes on that form. The curator page loads it from `/static/`
  through `posting_static_url`.
- **Similarity is in pgvector.** `curator_articles.title_embedding` and `curator_trends.embedding`
  are `vector` columns with no fixed size (`EMBED_MODEL` can change; vectors of another size are
  never compared, `vector.same_size`). `hub/core/vector.py` is the type, without numpy: it binds
  `"[...]"` text and reads back `array('f')`. Stored unit-length, so the inner product (`<#>`,
  negated) is the cosine. For you's background, scores and "Because you liked" are SQL, and
  cross-board trend links are one self-join; **story folding still groups in Python**, because it
  is greedy and depends on which leader is taken first, which no join expresses. No index yet:
  a week is ~14,000 rows, a sequential scan of which takes milliseconds; add HNSW if it grows.
  Tests need the extension, which the curator's `conftest.py` creates.
- **Threads and Instagram photos go through R2** (`hub/posting/services/r2.py`, below).

**R2.** Meta fetches a post's photo from a public https address, and nothing in the hub is public.
`meta_graph.fetchable_url` puts a sendable copy (only files under `generated/`; uploads and
author photos never leave the hub) in a public R2 bucket just before the container that names it
is made, and `clear_post_media` deletes it with the files a minute after the post. The name is an
HMAC of the file's name under the secret key: the same each time, so a retry overwrites and the
cleanup can work it out after the file is gone, and no one without the key can guess one. A
failed upload is retryable (nothing is posted yet); a failed delete only logs, and a **one-day
lifecycle rule on the bucket** is the backstop -- it also clears a quote card's copy, which
`clear_post_media` never sees because cards are a cache kept on disk. `media_is_public` is now
"all five `R2_*` settings, with an https `R2_PUBLIC_URL`"; `PUBLIC_BASE_URL` is gone. Requests
are signed with SigV4 by hand over httpx (`signed_headers`, checked against AWS's published
example): an SDK would be the largest dependency in the app for two calls. **Only run against
fakes here**: check the first real Threads and Instagram photo posts. Tests that post photos to
either call `tests/posting/r2_fake.use_r2(monkeypatch)`.

## Deployment and the cutover (phase 6)

`deploy/docker/README.md` is the server's manual and `docs/cutover.md` the move from the three old
stacks; the old deploy files stay in `legacy/*/deploy/` for the record.
- **Three containers** (`compose.yaml`): `postgres` (pgvector 0.8.1 on PostgreSQL 17, pinned by
  digest), `app` (one uvicorn worker) and `nginx`, published on `${HUB_BIND:-192.168.1.208:8001}`
  only. No cloudflared. Networks: `db` and `web` internal, `egress` the app's alone, `front`
  nginx's (Docker publishes no port for a container on internal networks only). Each container is
  read-only, a fixed uid (999, 10001, 101), `cap_drop: ALL`; the app writes `/data/media`,
  `/data/curator` and a tmpfs `/tmp`. Both env files are `format: raw`, as posting's were.
- **nginx sends `Host $http_host`**, port included: `ALLOWED_HOSTS` is matched with its port, and
  `$host` drops it, so every request would be refused. No HSTS (plain http) and no
  `/media/generated/` (R2 replaced it).
- **`DATABASE_PASSWORD` works in all three parts** (`hub/core/dburl.py`). Only posting applied it
  before; the curator and metrics read the password from the URL alone, so a password in its own
  setting reached posting and no one else.
- **The import** (`hub/legacy_import.py`, `scripts/import_legacy.py`) reads posting's and metrics'
  MySQL dumps, loaded into a throwaway MySQL (`compose.import.yaml`, `import-mysql.sh`), and the
  curator's SQLite file, which it copies with its `-wal` into scratch space first (the folder is
  mounted read-only, and SQLite cannot open a WAL database without writing beside it). Columns are
  matched by name and converted by the hub's column type; ids are kept and sequences reset; old
  columns with no place are listed, never guessed at. All of it is one transaction, loaded with
  `session_replication_role = replica` (foreign keys off while tables arrive in any order) and
  then every foreign key checked: a broken link rolls everything back unless
  `--keep-broken-links`. NUL characters, which PostgreSQL text and JSONB refuse, are dropped and
  counted. It refuses a database holding rows, apart from the rows the metrics migration seeds
  (`SEEDED`), which the old ones replace. Files are copied after the commit, skipping any of the
  same size, so an interrupted copy can be rerun. pymysql is in `requirements.txt` for this alone.
- **`DRY_RUN` is no way to check a cutover**: a dry run "sends" a due post to nobody and marks it
  posted. The rehearsal (`compose.restore-test.yaml` plus `compose.import.yaml`: no route out) is.
- **Backups** are `pg_dump -Fc` through `docker compose exec`, plus the media, the curator folder
  and both env files; the restore test restores one with `pg_restore`.
- **Built here without Debian's mirror**: Claude's cloud container could not reach
  `deb.debian.org` (the Dockerfile's one `apt-get`, for `fonts-dejavu-core`) and Docker Hub
  limited pulls, so images came from `mirror.gcr.io` (same digests) and the local build skipped
  the font. The server builds `Dockerfile` as written.

## Decided by the operator (2026-12-06)

These are the target; the reasons are in `docs/hub-plan.md`.
- **One app, one database: PostgreSQL 17 with pgvector.** Curator tables get the prefix
  `curator_` (the posting app and the curator both have a `published_posts` table). Metrics
  was to be prefixed `metrics_`; it got a schema instead, for the reason above.
- **Reachable only over WireGuard or the home network.** No Cloudflare tunnel and nothing
  inbound from the internet. Instagram and Threads fetch post photos by URL, so those photos
  go through a public Cloudflare R2 bucket under random names, deleted after posting, with a
  one-day lifecycle rule as a backstop.
- **The LLM work stays on the PC's GPU** (Ollama on the PC, reached over the home network).
  When the two Ollama clients merge, the curator's is the base.
- **Approved changes go straight to `main`** (the standing rule of the original repos).
  Nothing deploys by itself.

## House style

The rules of the three apps' CLAUDE.md files apply here; they agreed on the essentials:
- Comments explain why. The code says what.
- All datetimes in the database are naive UTC; convert for display only through the time
  helpers.
- Redirects that carry a message are encoded (`see_other` / `_redirect`).
- Jinja context keys are never `values`, `items` or `keys`.
- Scripts build DOM with elements and `textContent`, never `innerHTML` with unescaped text.
- Static files are linked through `static_url()`.
- `[hidden] { display: none !important }` stays in each stylesheet.
- Pin the clock in tests (`now=` / `after=`).
