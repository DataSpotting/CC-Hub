# CC-CypherMetrics

Read-only analytics for the channel and the posting app's readings: one metrics
database and a dashboard that works from a phone.

## Status

Build step 1 of 7: metrics database, tables and migration setup. Next: the
YouTube backfill, then the diagnosis report.

## Design decisions

- Separate MySQL database on the posting stack's server, with its own user
  granted only that database. This app is the only writer; other apps send
  readings over HTTP on the internal network with a token.
- One wide `item_snapshot` table for numbers every platform has, plus a typed
  extension table per platform (`youtube_item_snapshot`). No JSON columns, no
  long-form metrics table.
- Anything that changes over time is a snapshot tied to a moment; facts that do
  not change sit on `content_item`.
- YouTube is stored daily per video (`item_snapshot.reading_date`, unique per
  item and day). The last few days are re-read on every pull and overwritten,
  because YouTube revises them. Zone is noted on `account.timezone`.
- `content_text` gets a new row only when `body_hash` changes; `sentiment`
  hangs off the text version it scored.
- Deleted or private items stay (`content_item.availability`).
- Shorts are marked from the start with `content_item.kind = 'short'`.
- Eras are labels applied at query time and come later.
- Attribution is per platform, from YouTube's traffic report by referring site
  (`traffic_snapshot.referrer`).

## Development

    pip install -e '.[dev]'
    cp .env.example .env     # then export the variables
    cypher-metrics-migrate   # applies migrations/*.sql in order
    pytest                   # starts a throwaway MariaDB/MySQL, if installed

Migrations are additive: add a new numbered file, never edit an applied one.
Keep SQL portable between MySQL 8 and MariaDB.

## Before anything goes public

- NRC lexicon is non-commercial research use: get permission first.
- Read YouTube's API terms on storage duration and display.
- Confirm Cloudflare Access is available on the operator's plan.
