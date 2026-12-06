# CC-Hub: one app in place of curator + posting + metrics

## Context

Three Python apps run on the home server and talk to each other over HTTP:

| App | Size | Database | How it's reached | Containers |
|---|---|---|---|---|
| CC-SocialPosting | ~26.7k lines, 105 endpoints | MySQL | Cloudflare tunnel | mysql, app, nginx, cloudflared |
| CC-NewsCurator | ~14.5k lines, 48 endpoints | SQLite | LAN :8001 | curator |
| CC-CypherMetrics | ~7.6k lines | own MySQL database on the posting server | LAN :8002 | run, web |

What keeping them separate costs:
- **Connections between the apps:**
  - `/api/curator/*`: six endpoints, `CURATOR_API_TOKEN`, a wake-and-wait step, separate media uploads, idempotency keys.
  - `/api/export/*` in two apps, with two `METRICS_API_TOKEN`s.
  - A daily copy of posting and curator data into the metrics app.
  - The meme/card popup that sends a picture back (`CURATOR_ORIGIN`).
  - The shared `posting-db` and `posting-api` networks.
- **Three logins.**
- **About 2k lines kept in step by hand.**
- **The posting app is reachable from the internet** through the tunnel.

### Decided by the operator
- **One app** in a **new private repo, `DataSpotting/CC-Hub`**, built from copies.
- **The existing repos are not touched:** CC-SocialPosting, CC-NewsCurator, CC-CypherMetrics and CC-CyWebsite.
- **PostgreSQL 17 + pgvector.**
- **Everything reachable only over WireGuard / the home network.** Nothing in the hub is open to the internet.
- **LLM work stays on the PC's GPU** (Ollama), as now.
- **CC-NewsCurator remains** the standalone SQLite/Windows edition. The .exe is built from it, as a separate task.
- **CC-CyWebsite is unchanged.**
- **Nothing is built until the operator says to start.**

## Target shape

**One FastAPI process, one PostgreSQL database, one login, one scheduler. Three containers instead of seven:**

| Container | Notes |
|---|---|
| `postgres` | pgvector image, pinned by tag and digest |
| `app` | one uvicorn worker |
| `nginx` | published only on the LAN address, `192.168.1.208:8001` |

- **No cloudflared and no inbound path from the internet.** The phone reaches the hub through WireGuard, as it reaches the curator today. Nothing is port-forwarded on the router.
- **Networks:**
  - `db` and `web` are internal.
  - `egress` is for the app only. It reaches the platforms, Google/GDELT, YouTube, R2, and the PC (Ollama, page reader).
- **Plain http over the LAN and WireGuard** (WireGuard encrypts it), as the curator and metrics pages work today.
  - The posting app's Secure cookie follows the scheme of each request, as the curator's does. It no longer follows `PUBLIC_BASE_URL`.
  - A real certificate for a private hostname (DNS-01 through Cloudflare) can be added later; it is not needed.

### Repo
- Built from fresh clones that keep their history, using `git filter-repo --to-subdirectory-filter` and `merge --allow-unrelated-histories` on the clones only. The originals are never pushed to.
- Layout from the first commit:

| Folder | Holds |
|---|---|
| `hub/posting` | was `app/` + `services/` |
| `hub/curator` | the curator |
| `hub/metrics` | was `cypher_metrics/` |
| `hub/core` | config, db, auth, time helpers, Ollama client, article text, tones, threads |

- The moves are rename-only commits, so `git log --follow` and blame survive. Imports, test patch targets (`bind_app_sessionmaker`), Alembic `env.py` and the Dockerfile are updated in a separate commit. The full test suite and `ruff` prove that step.
- URLs: `/posting/…`, `/curator/…`, `/metrics/…`, one shared header. `/` is a small home page linking the three.
- **The page reader** stays on the PC, in CC-NewsCurator. The hub only calls it.

## Instagram and Threads photos: Cloudflare R2

- **Why:** Meta's servers download a post's picture from a public https address. With nothing public at home, the hub uploads each picture to a public **R2 bucket** instead.
- **Who it affects:** Facebook, Bluesky and Mastodon take the file directly, so they are unaffected.
- **How it works:**
  - The picture gets a random 32-hex name.
  - The app deletes it with the post's other media: `schedule_media_cleanup`, about a minute after posting.
  - A **bucket lifecycle rule deletes anything older than 1 day** as a backstop.
- **The key:** an R2 API token scoped to that one bucket, write-only. It is stored like the platform credentials.
- **Code changes:**
  - `meta_graph.public_url_for` uploads and returns the R2 URL.
  - `media_is_public` becomes "R2 is configured".
  - Cleanup also deletes the object.
  - The `httpx` S3 signing is small (SigV4); no SDK is needed.
- **Not chosen:** a public Google Drive. It needs a Google sign-in with access to the Drive, and its public links often return a web page rather than the image, so Meta's fetch would fail. A tunnel serving only the photos would still leave an inbound path.
- **Verification:** R2 has only been run against fakes here. Check the first real Instagram and Threads photo posts.

## The PC's GPU: unchanged

- Ollama stays on the PC (`OLLAMA_URL=http://192.168.1.77:11434`), reached over `egress` as the curator container does now.
- **The merged Ollama client is the curator's.** It keeps:
  - `ollama_timeout`: a 10 s connect, then the full read timeout;
  - `num_predict` on every call;
  - `free_gpu`;
  - `fit_context` / `context_for`;
  - the `/api/tags` readiness check;
  - embedding models left out of lists.
- The posting app's A/B wording, meme ideas and summaries move onto that client.
- Settings:
  - `OLLAMA_MODEL` is for scoring.
  - `DRAFT_MODEL` is for drafts, summaries, A/B wording and meme ideas.
  - `EMBED_MODEL` is unchanged.
- These keep working as they do now: the scoring window, Try a model, `score --compare`, Catch up, and fail-fast when the PC is off.
- pgvector only stores and searches embeddings. Ollama on the GPU still makes them.
- A PC that is off never holds up a send. Ollama calls are async with short connect timeouts, and CPU-heavy work runs in worker threads.

## Database: PostgreSQL 17 + pgvector

**Gains:**
- Transactional DDL: a failed migration rolls back whole.
- `vector` columns with an index for headline and trend embeddings. `stories.py` and `foryou.py` similarity moves into SQL.
- Full-text search later.
- `ON CONFLICT` upserts and partial indexes.

**Porting** (drivers move to `asyncpg` / `psycopg`):

- **Posting:**
  - `GET_LOCK` becomes `pg_try_advisory_lock` on the long-lived session. Keep `_verify_lock`.
  - Native ENUMs (about 6 files) become strings with CHECK constraints.
  - `on_duplicate_key` becomes `on_conflict_do_update`.
  - About 21 `mysql.` dialect type uses become generic or Postgres types.
  - Review the search `REPLACE`/`CHAR_LENGTH` chain.
  - Audit case-sensitivity: MySQL compared case-insensitively. Check each `LIKE` and each unique string column (quotes, authors, `external_ref`, title hashes), and use `ILIKE` or `lower()` indexes where that was relied on.
  - READ COMMITTED makes the send-lock "commit to refresh" step unneeded but harmless.
- **Metrics:**
  - Review about 155 raw `text()` queries.
  - 24 `ON DUPLICATE KEY UPDATE` statements become `ON CONFLICT … DO UPDATE`.
  - The 17 pymysql migrations become one Alembic baseline.
  - The "No JSON columns" rule stays.
- **Curator:**
  - Drop aiosqlite, WAL, `_upgrade_schema`, `drop_retired` and the SQLite backup.
  - Embeddings become `vector(n)`.
  - JSON becomes JSONB, with `none_as_null` kept.
- **Tests:** one Postgres `conftest.py` with a real database per run. Each test runs in a transaction that is rolled back, which replaces the DELETE-not-TRUNCATE workaround.
- **Data move:** `pgloader` (MySQL → Postgres, SQLite → Postgres), wrapped by `scripts/import_legacy.py`, which:
  - keeps ids;
  - resets sequences;
  - converts embeddings;
  - prefixes the curator's tables `curator_` (both posting and the curator have `published_posts`) and puts the metrics tables in the `metrics` schema;
  - moves curator media to `MEDIA_ROOT/curator/`.

  It only **reads** the backups. The old databases are never written to.

  *As built (phase 6):* no pgloader. The script reads the dumps loaded into a throwaway MySQL and the curator's SQLite itself, converting each column by the hub's own type, in one transaction with every link checked (`hub/legacy_import.py`; CLAUDE.md, "Deployment and the cutover"). The curator's photos and ratings go to `CURATOR_DATA_DIR`, where the hub's curator reads them, not `MEDIA_ROOT/curator/`.
- **Backups:** `pg_dump -Fc` through `docker compose exec`. Update the nightly backup and the restore-test compose to match.

## This session: what "start" covers

Phase 1 only. The goal is a working CC-Hub repo with the three histories and the final folder layout. Postgres porting starts in the next session.

1. **Create the repo.** Run `gh api orgs/DataSpotting/repos -f name=CC-Hub -F private=true`.
   - If the org refuses, stop and tell the operator. Do not create it under a personal account.
   - Then attach it with `add_repo` (push access).
2. **Set up the tools and clones.**
   - Install `git-filter-repo` with pip, in the scratchpad.
   - Make fresh clones of the three repos in the scratchpad.
   - Run `filter-repo --to-subdirectory-filter` on each clone only. **The originals are never pushed to.**
3. **Build CC-Hub.** It starts from the posting clone; merge the curator and metrics clones in with `--allow-unrelated-histories`.
4. **Commit the folder layout.**
   - First commit: rename-only moves into `hub/posting` (from `app/` and `services/`), `hub/curator`, `hub/metrics`, plus `migrations/` and `tests/` per part.
   - Second commit: fix the imports, test patch targets, `alembic` `env.py`, `pyproject` and the Dockerfile paths.
5. **Prove the layout before any porting.**
   - Run `ruff` and each suite's tests.
   - Curator: SQLite, as now.
   - Posting and metrics: they need MySQL, which isn't installed here. Install it, or record clearly which suites could not run.
6. **Write the merged CLAUDE.md and README**, saying the port to Postgres is in progress.
7. **Push.**
   - Push to `main` in CC-Hub, the new repo's default branch. This follows the operator's standing rule that approved changes go straight to `main`.
   - Report the repo link and what ran.

## Phases

0. **Backups.** Take, without touching the running apps:
   - the posting MySQL dump;
   - the metrics database dump;
   - the curator SQLite (online backup);
   - every `media/` folder;
   - all env files.

   Carry **`CREDENTIAL_ENCRYPTION_KEY`** (platform tokens) and **`METRICS_SECRET_KEY`** (metrics vault, YouTube grant) over unchanged.
1. **Create `CC-Hub`.**
   - `gh api orgs/DataSpotting/repos -F private=true`, then `add_repo`.
   - Import the three histories from fresh clones.
   - Rename-only commits into `hub/…`, then the import/path fix commit.
   - Write one merged CLAUDE.md that keeps every rule that still holds.
2. **Postgres and one schema.**
   - Port posting first, until its ~990 tests pass.
   - Add the curator tables, prefixed `curator_`, and the metrics tables in a `metrics` schema. **Done 2026-12-06** (CLAUDE.md, phases 2a and 2b).
   - Port their SQL.
   - Move all suites onto the shared `conftest.py`.
3. **One process.** **Done 2026-12-06** (CLAUDE.md, "One process"). Two departures: the curator and metrics are *mounted* apps under `/curator` and `/metrics`, not routers, and posting stays at the root for now. `PUBLIC_BASE_URL` is not split yet; that goes with R2 (phase 5).
   - Merge the Settings classes into one env file. Settings that clash: `OLLAMA_MODEL`, `READER_*`, `APP_TIMEZONE`, and `PUBLIC_BASE_URL`, which is split into the app's own URL and the R2 settings.
   - The curator and metrics web modules become `APIRouter`s behind one `require_login` and its throttle (Argon2, from posting). The curator's and metrics' own auth code goes.
   - Keep the Host and Origin checks on POSTs (the curator's DNS-rebinding guard).
   - The lifespan starts the scheduler (advisory lock, reclaim), then registers the curator's jobs and the metrics daily pull and "Pull now".
4. **Replace the cross-app HTTP calls with direct calls.** Done 2026-12-06, apart from 4b (later, as planned). **The hand-off** (CLAUDE.md, "Direct calls"). Departures: the curator's row and posting's are still two commits, kept safe by `external_ref` (one transaction needs shared sessions, phase 5); "unreachable" became "posting failed" (`PostingUnavailable`), kept because posting's database can still fail; photos are copied into posting's uploads rather than passed by path, so posting can delete its copy after the send. **Done: the meme and quote card popup** is same-origin (no `CURATOR_ORIGIN`, `DROPLET_PUBLIC_URL`); kept as a popup rather than a dialog until phase 5 merges the makers. **Metrics 4a**: the export routes became functions the metrics clients call in the process, and `METRICS_API_TOKEN` is gone everywhere; departure: the pullers were kept (only the clients changed), since they are the in-process copy the plan describes and their tests carried over unchanged.
   - Turn the hand-off logic into a service. Approve creates the `scheduled_posts` row in the same transaction, keeping `external_ref` unique.
   - Delete:
     - `droplet.py`;
     - wake-and-wait;
     - `/api/curator/*`;
     - the media upload route;
     - the "unreachable" states;
     - `CURATOR_API_TOKEN`;
     - `CURATOR_ORIGIN`.
   - Status, edits and engagement read posting's tables directly.
   - The meme and quote-card makers become a same-origin dialog on the draft page.
   - **Metrics 4a:** an in-process copy from the live tables replaces the three pullers and clients.
   - **Metrics 4b (later):** query the live tables directly.
   - Remove `/api/export/*` and both `METRICS_API_TOKEN`s.
5. **Remove the duplicates, keeping one each:**
   - tones;
   - article text, Google News decoding and paywall checks;
   - the Ollama client (the curator's);
   - the page-reader client;
   - `---` threads;
   - A/B tests;
   - `image_drop.js`;
   - time helpers.

   Then move similarity into pgvector. Add R2 for Meta photos.
6. **Deploy and cut over.**
   - Write `deploy/docker/`: the three containers, nginx on the LAN address only, no cloudflared.
   - Create the R2 bucket, its lifecycle rule and its scoped token.
   - Rehearse on restored backups with no route out and `DRY_RUN`.
   - **Cutover:**
     1. Stop the old stacks. The operator does this; their code and data stay as they are.
     2. Take final backups.
     3. Run `import_legacy.py`.
     4. Start the hub and verify.
   - **Rolling back** means starting the old stacks again. Keep them for a few weeks.
   - Remove the `post.cypherreport.com` tunnel hostname from Cloudflare only after the hub is proven.

   *Status (2026-12-06):* prepared, not carried out. `deploy/docker/` (with its README), the import, the backups and the rehearsal are written and were run end to end in Docker on fake data; the steps are `docs/cutover.md`. The rehearsal uses no `DRY_RUN` on the real hub: a dry run marks due posts as posted. Creating the R2 bucket, the cutover and removing the tunnel hostname are the operator's.
7. **Afterwards:** whether to archive the old posting and metrics repos is the operator's decision. CC-NewsCurator carries on as the standalone edition.

## Checklist: what must still work

- **Posting:**
  - credentials for every platform, and token renewal;
  - one-offs and repeating series;
  - Automation schedules;
  - quote cards, memes, GIFs, the photo library;
  - threads and A/B tests;
  - readings at 1, 7, 15 and 30 days;
  - comments, followers, full history;
  - the Results and Failures pages;
  - **Instagram and Threads photos, now through R2.**
- **Curator:**
  - collection every 4 hours, and trends;
  - MBFC ratings and bridges;
  - scoring and the window on the PC's GPU;
  - story folding and For you;
  - drafts, summaries in each tone, Try a model;
  - the page reader;
  - prune and search.
- **Metrics:**
  - the YouTube pull (refresh token, reporting job, cursors);
  - eras, shows, retention, titles, comments;
  - A/B lessons and the weekly brief.
- **Access:** WireGuard from the phone and the home network, with one password.
- **Operations:**
  - the nightly `pg_dump`;
  - health checks;
  - read-only, non-root containers with `cap_drop: ALL`.

## Trade-offs being accepted

- **One process holds everything.** The web-page fetching (curator) runs beside the platform tokens and the YouTube grant. With nothing inbound from the internet, an attacker would first need to be on the LAN or the VPN. The public-address checks on every fetch (`fulltext.is_public`) remain.
- **One process means one crash takes everything down.** A curator crash stops posting too. The claim and the advisory lock still prevent double posts.
- **The curators will drift apart.** CC-Hub's curator and CC-NewsCurator are separate copies; fixes have to be carried across by hand.
- **Postgres porting** costs about a week, mostly the metrics SQL.
- **Development in Docker**, not natively on Windows.
- **Nothing in the hub is reachable without the VPN.**

## Verification

- **Tests:** all suites pass on Postgres, and `ruff` is clean.
- **Data:** `import_legacy.py` against real backups. Check:
  - row counts per table;
  - spot-checked ids, JSON and embeddings.
- **Playwright on the restored copy (`DRY_RUN`):**
  - log in once;
  - draft and approve a curator story, and see it pending in posting;
  - the metrics pages render history.
- **Exposure:** from outside the LAN and VPN, nothing answers. Inside, everything does.
- **GPU:** from the app container, `/api/tags` on the PC answers. Score one article and draft one post; `ollama ps` on the PC shows the model.
- **R2:** a dry-run upload and delete. Then the first real Instagram and Threads photo posts.
- **After cutover**, watch:
  - the first scheduled send;
  - the first curator cycle and window;
  - the first metrics and YouTube pulls;
  - the first nightly backup.

## Separate task (not this plan): curator .exe from CC-NewsCurator

- Data and `.env` in `%LOCALAPPDATA%`.
- First-run `init`/`seed` with time zone and location, and a neutral seed.
- PyInstaller with `templates/`, `static/` and `aliases.json` bundled, plus hidden imports.
- A clear message when Ollama isn't running.
