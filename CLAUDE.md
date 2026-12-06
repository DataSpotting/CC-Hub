# Notes for future sessions

CC-Hub is the operator's posting app, news curator and metrics app merged into one. The plan,
with the operator's decisions and the phases, is `docs/hub-plan.md`: read it before changing
anything structural. Each part's own notes are still in `docs/<part>/CLAUDE.md` and still hold
for that part (the reasons behind its decisions are all there). Read the relevant one before
touching a part, mapping its paths with the table below.

## Where this stands

**Phase 1 is done: one repository, one package layout, nothing else changed.** The three parts
still run as they did before the merge, each with its own database: posting and metrics on
MySQL, the curator on SQLite. They still talk over HTTP (`/api/curator/*`, `/api/export/*`), and
each still has its own login, settings and entry point. Next is phase 2 (PostgreSQL, one schema),
then one process, then the HTTP calls between parts replaced by direct calls.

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
| `hub/metrics/`, `hub/metrics/migrations/` | CC-CypherMetrics `cypher_metrics/`, `migrations/` |
| `tests/{posting,curator,metrics}/` | each app's tests (`curator/tests/` for the curator) |
| `scripts/{posting,metrics}/` | each app's `scripts/` |
| `docs/{posting,curator,metrics}/` | each app's `docs/`, README and CLAUDE.md |
| `legacy/{posting,curator,metrics}/` | each app's deploy files and project config, for reference until the hub's own deployment replaces them |

Imports follow: `app.X` became `hub.posting.X`, `services.X` became `hub.posting.services.X`,
`curator.X` became `hub.curator.X` (its tests `tests.curator.X`), and `cypher_metrics.X` became
`hub.metrics.X`. The bare name `cypher_metrics` is still the metrics **database's** name
(`metrics_db_name`) and was deliberately left alone, as was `"app.bsky..."` (Bluesky's API).

Path anchors that moved with the code:
- `hub/posting/config.py`: `PROJECT_ROOT` is still the repository root (`.env` and `media/`
  live there, as before). Templates, static files and fonts are under `PACKAGE_DIR`, the posting
  package.
- `hub/metrics/migrate.py`: `MIGRATIONS_DIR` is beside the package (`hub/metrics/migrations/`).
- Scripts in `scripts/<part>/` put the repository root on `sys.path` (`parents[2]`).
- The curator still finds `.env`, `data/`, templates and static files from its own package
  folder (`CURATOR_ROOT`, `hub/curator/`), as before.

## Environment

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt ruff==0.17.6
.venv/bin/python -m pytest tests/curator      # SQLite in temp dirs; no services
.venv/bin/python -m pytest tests/metrics      # starts its own throwaway mysqld if one is installed
.venv/bin/python -m pytest tests/posting      # needs MySQL on 127.0.0.1:3307, user smp/devpass
.venv/bin/ruff check hub/posting hub/curator scripts/posting tests/curator migrations
```

Run the suites one part at a time; each has its own `conftest.py` and database.

**Test results when the repository was assembled (2026-12-06; Python 3.13, MySQL 8.0.46):**
- Posting: 1,548 passed.
- Curator: 688 passed.
- Metrics: 209 passed and 6 failed. **The same 6 fail in the untouched CC-CypherMetrics on the
  same setup, so they predate the merge.** Likely causes, not yet confirmed:
  - Four `test_analysis_update.py` / `test_web.py` page tests ask for `?period=28` counted
    from the real date, while `dashboard_seed.LAST_DAY` is fixed at 2026-10-30, so the window
    is now empty. These tests need their clock pinned.
  - The two `test_youtube_puller.py` "refused row" tests send `10 ** 30`. asyncmy rejects it on
    the client side with an `OverflowError`, which the puller does not catch as a refused row.
- Where `mysqld` cannot use `/tmp` (as in Claude's cloud container), run the metrics suite with
  `TMPDIR` set to a folder MySQL may use. There, `user = mysql` in Ubuntu's `mysqld.cnf` must
  become `root`, because the suite's throwaway server is initialised in a folder only root can
  open.

**Ruff:** pinned to 0.17.6, the version both the posting app and the curator passed with
before the merge (0.8.6 flags code they had considered clean). The command above covers
what was linted before the merge, and it passes. `hub/metrics`, `scripts/metrics`,
`tests/metrics` and `tests/posting` were never linted with these rules and still have findings,
which predate the merge; clean them in a commit of their own, not mixed into a structural change.

**Dependencies:** exact pins (`requirements.txt`), as the posting app always had, since the hub
is one server deployment. The curator's and metrics app's ranges are kept in
`legacy/*/requirements.txt`. pydantic and SQLAlchemy were raised to the floors the curator and
metrics app needed (2.12, 2.0.41). SQLAlchemy stays on 2.0, because 2.1 changes the API.
`aiosqlite` is held at 0.17.0 because the Reddit library (asyncpraw 7.8.1) caps it there. The
curator's suite passes on it, with one harmless "Event loop is closed" warning from that
version's worker thread. Both go away with the move to PostgreSQL. asyncpraw 8 drops the cap,
but it is a major upgrade of the Reddit code, so it gets a change of its own.

## Decided by the operator (2026-12-06)

These are the target; the reasons are in `docs/hub-plan.md`.
- **One app, one database: PostgreSQL 17 with pgvector.** Curator tables get the prefix
  `curator_` and metrics tables `metrics_`: the posting app and the curator both have a
  `published_posts` table.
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
