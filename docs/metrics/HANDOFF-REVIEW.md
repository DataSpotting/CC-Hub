# CC-CypherMetrics: review handoff

Paste this into a chat that can see the operator's other repos (the curator and
the posting app). Repo: `DataSpotting/CC-CypherMetrics`, branch
`ccr-2aa9004e-unxque`.

## What this app is

Read-only analytics for the YouTube channel and the posting app's readings: one
metrics database and a phone-friendly dashboard. Full design: the "Metrics
database design" doc (https://claude.ai/artifact/1L2Xf9w4hLtY9Zgvcc5Sw4) and
`README.md` in the repo.

Decisions already made (do not re-open without a reason):

- Separate database on the posting stack's MySQL server, own user granted only
  that database. This app is the only writer.
- Other apps (the posting app) push readings over HTTP on the internal network,
  authenticated with a token. Writes never go through the tunnel.
- One wide `item_snapshot` table plus a typed extension table per platform. No
  JSON columns, no long-form metrics table.
- YouTube stored daily per video, last few days re-read and overwritten.
  Shorts marked from the start. Deleted/private videos kept.
- Attribution per platform only, via YouTube's traffic report by referring site.
- Runs behind a Cloudflare tunnel with Cloudflare Access (operator's email only)
  and keeps its own login.

## What has been built so far (build step 1 of 7)

- `migrations/0001_core.sql`, `0002_seed_sources.sql`: all tables from the design.
- `cypher_metrics/migrate.py`: applies numbered SQL files, records them in
  `schema_migrations`. `cypher_metrics/db.py`: connection from `METRICS_DB_*`
  environment variables.
- `tests/test_migrations.py`: runs against a throwaway MariaDB. Not yet run on
  MySQL 8.
- Nothing else exists yet: no YouTube code, no web app, no login, no Docker setup.

## Why this review is needed

The session that wrote this could not see the curator or posting app repos, so
the stack choices were guessed: Python 3.11+, `pymysql`, plain SQL migrations,
no ORM. Please:

1. Read the curator's and the posting app's `CLAUDE.md` and compare with this
   repo's conventions: language/framework, migration tool, config and secrets
   handling, Docker layout on the home server, the login pattern, and how the
   curator already calls the posting app over HTTP with a token. List every
   mismatch and recommend whether to change this repo or keep the difference.
2. Review the schema in `migrations/0001_core.sql` against the design doc and
   against how the posting app's `engagement_snapshots` data looks, so its
   history can be backfilled without loss. Check in particular:
   - `item_snapshot.reading_date` uniqueness (daily rows overwritten) versus
     the posting app's append-only readings (`reading_date` NULL).
   - `post_ref` as an opaque id of the posting app's post.
   - Anything the posting app records that has no column here.
3. Check the SQL is valid and behaves the same on the MySQL version the posting
   stack runs (the tests used MariaDB 10.11).
4. Report findings; do not rewrite the repo unless asked.

## Requirement: keys and tokens must be addable after the app is created

The operator needs to be able to add and change secrets after the app is built
and deployed, without editing code or rebuilding the image. Today the repo only
reads the five `METRICS_DB_*` variables (see `.env.example`). The reviewer
should propose, matching the operator's existing pattern in the other apps, how
each of these will be supplied and stored:

| Secret | Used for | Notes |
| --- | --- | --- |
| Database password | the app's own MySQL user | already an env var |
| Google OAuth client id and secret | YouTube Data and Analytics APIs | desktop client, scopes `youtube.readonly` and `yt-analytics.readonly` |
| YouTube refresh token | pulls on a schedule | obtained once by the operator; must be stored somewhere writable and persistent (it is not a build-time value) and should survive restarts and redeploys |
| Ingest token | the posting app pushing readings in | must be set on both apps; rotating it should not need a rebuild |
| App login credentials / session secret | the app's own login | follow the curator's login pattern |
| Cloudflare tunnel token | tunnel to the home server | deployment-level |

Questions the reviewer should answer:

- How do the other apps load secrets (env file, Docker secrets, a settings page,
  a database table)? The new app should do the same.
- Is there a simple way for the operator to add or rotate a key after
  deployment, such as editing an env or secrets file and restarting, or an admin
  page behind the login? Recommend one.
- Where should the refreshed YouTube token live so a restart does not lose it,
  and how does the operator re-authorise if it is revoked?
- Secrets must never be committed; `.env` is already git-ignored.

## Still open (not for this review to decide)

- Google Cloud setup (APIs enabled, OAuth client, consent screen published to
  production) is done by the operator.
- Revenue scope and Partner Program membership, Substack stats access, and
  eras are undecided.
- Before anything goes public: NRC lexicon permission, YouTube API terms,
  Cloudflare Access plan check.
