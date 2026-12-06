# Notes for future sessions

CC-Hub is the operator's posting app, news curator and metrics app merged into one. The plan,
with the operator's decisions and the phases, is `docs/hub-plan.md`: read it before changing
anything structural. Each part's own notes are still in `docs/<part>/CLAUDE.md` and still hold
for that part (the reasons behind its decisions are all there). Read the relevant one before
touching a part, mapping its paths with the table below.

## Where this stands

**Phases 1 and 2 are done: one repository, one package layout, and all three parts on
PostgreSQL in one database** (posting in `public`, the curator's tables prefixed `curator_`,
metrics in a schema of its own, `metrics`; Alembic owns all three). The parts still talk
over HTTP (`/api/curator/*`, `/api/export/*`), and each still has its own login, settings and
entry point. Next comes one process (phase 3), then the HTTP calls between parts replaced by
direct calls.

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
- The curator still finds `.env`, `data/` (photos and rating files), templates and static files
  from its own package folder (`CURATOR_ROOT`, `hub/curator/`), as before. Its database is
  `DATABASE_URL`, the same as the posting app's, and so is the metrics app's.

## Environment

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt ruff==0.17.6
.venv/bin/python -m pytest tests/curator      # needs PostgreSQL, as posting does
.venv/bin/python -m pytest tests/metrics      # needs PostgreSQL too
.venv/bin/python -m pytest tests/posting      # needs PostgreSQL on 127.0.0.1:5433, user hub/devpass
.venv/bin/ruff check hub/posting hub/curator scripts/posting tests/curator migrations
```

Run the suites one part at a time; each has its own `conftest.py` and database.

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
- **JSON is JSONB**, `none_as_null` kept where it was. Headline embeddings stay float32 bytes
  (`bytea`) for now; moving them to pgvector is phase 5.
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
