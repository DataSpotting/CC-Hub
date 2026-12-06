# CC-CypherMetrics

Read-only analytics for the channel and the posting app's readings: one metrics
database and a dashboard that works from a phone.

## Status

Metrics database and migrations, the pulls from the posting app and from YouTube (run
daily by a Docker service), and the dashboard with its admin page (a second service,
`python -m cypher_metrics.web`), all in `deploy/docker/`. The dashboard also has the analysis
of the posting app's posts (moved from that app) and a weekly brief. Next: Substack; later a
"worth a look" box for posts far below usual.

## Design decisions

- Separate MySQL database on the posting stack's server, with its own user
  granted only that database. This app is the only writer; other apps send
  readings over HTTP on the internal network with a token.
- One wide `item_snapshot` table for numbers every platform has, plus a typed
  extension table per platform (`youtube_item_snapshot`). No JSON columns, no
  long-form metrics table.
- `item_snapshot.basis` says what a row's numbers mean: `daily` (that day's
  increment, `reading_date` set) or `cumulative` (a running total at
  `taken_at`). Never sum across the two. `source_ref` names the row in the app
  it came from and is unique, so a repeated pull or backfill is a no-op.
- Platform ids are case-sensitive (`utf8mb4_bin`). Re-reading a day must use
  `INSERT ... ON DUPLICATE KEY UPDATE`, not `REPLACE`, which cascades away the
  day's traffic and search-term rows.
- `content_item.post_ref` is the posting app's `published_posts.id` (one per
  platform), not `scheduled_posts.id`.
- The posting app is read by this app (pull), over the internal network with a
  token of its own; it does not push.
- Anything that changes over time is a snapshot tied to a moment; facts that do
  not change sit on `content_item`.
- YouTube is stored daily per video (`item_snapshot.reading_date`, unique per
  item and day). The last few days are re-read on every pull and overwritten,
  because YouTube revises them. Zone is noted on `account.timezone`.
- `content_text` gets a new row only when `body_hash` changes; `sentiment`
  hangs off the text version it scored.
- Deleted or private items stay (`content_item.availability`).
- Shorts are marked from the start with `content_item.kind = 'short'`.
- Eras (and breaks) are labels applied at query time, set on the dashboard's Eras page
  (table `era`), never hard-coded.
- Attribution is per platform, from YouTube's traffic report by referring site
  (`traffic_snapshot.referrer`).
- Each app has one job: the posting app posts and reads numbers, the curator drafts news, this
  app analyses. Analysis runs on the daily copy; nothing here is live and nothing alerts yet.

## Development

    pip install -e '.[dev]'
    cp .env.example .env     # then export the variables
    cypher-metrics-migrate   # applies migrations/*.sql in order
    cypher-metrics-pull      # one pull from the posting app (needs POSTING_API_TOKEN)
    cypher-metrics-run       # migrate, then pull daily at PULL_TIME (what the container runs)
    python -m cypher_metrics.pull youtube   # pull one source now (posting | youtube)
    python -m cypher_metrics.web            # the dashboard on 127.0.0.1:8002 (needs METRICS_PASSWORD_HASH
                                            # and METRICS_SESSION_SECRET: scripts/dashboard_setup.py .env)
    pytest                   # starts a throwaway MariaDB/MySQL, if installed

Migrations are additive: add a new numbered file, never edit an applied one.
Keep SQL portable between MySQL 8 and MariaDB.

## Time zone

The correct zone for all three apps is Central: `APP_TIMEZONE=America/Chicago` (CST/CDT,
following the clock change; not a fixed UTC-6). Storage is naive UTC everywhere. The
posting app's code default is still `America/New_York`, so its `app.env` must set it.

## Before anything goes public

- NRC lexicon is non-commercial research use: get permission first.
- Read YouTube's API terms on storage duration and display.
- Confirm Cloudflare Access is available on the operator's plan.
