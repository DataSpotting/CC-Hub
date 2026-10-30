# CC-CypherMetrics

Read-only analytics app; see README.md for the design decisions.

- Only this app writes to the metrics database. Other apps hand readings over HTTP.
- Schema changes are additive: new numbered file in `migrations/`, never edit an applied one.
- No JSON columns, no long-form metrics table.
- Conventions here were set without access to the curator's and posting app's
  CLAUDE.md files; reconcile with them when those are available.
- Tests: `pytest` (uses a throwaway MariaDB/MySQL server if installed).
- Pulling from the posting app (`puller.py`) is idempotent: posts and follower days are
  upserts, a reading's `source_ref` is unique, and each page is stored in one transaction with
  its cursor (`pull_cursor`). Upserts repeat their bound parameters in `ON DUPLICATE KEY
  UPDATE` rather than `VALUES()`, which MySQL deprecates and MariaDB spells differently.
  A reading whose post has not been pulled stops that stream, cursor behind it.
- Migrations run on pymysql (sync, a CLI step); the app and pullers are async
  (SQLAlchemy + asyncmy), like the other two apps.
- The operator's time zone is Central, `America/Chicago` (CST/CDT), in all three apps. Never a
  fixed UTC-6. Storage is naive UTC. The daily pull is `PULL_TIME` local (`schedule.next_run`
  walks the local calendar, so it stays at 05:00 across clock changes); a restart pulls at once
  only if today's is missing (`pull_cursor` stream `complete`, set only when every stream
  finished).
- Docker: `python -m cypher_metrics.run` from `/app`, not pip-installed (migrate.py finds
  `migrations/` beside the package). Joins the posting stack's external `posting-db` and
  `posting-api` networks; health is a heartbeat file, not the last pull's result.
- YouTube: sign-in is a refresh token minted once on the operator's own computer by
  `scripts/youtube_auth.py` (stdlib only, loopback + PKCE, Desktop client) and kept in
  `metrics.env`; `youtube/client.py` exchanges it for access tokens and tells a revoked grant
  (`YouTubeAuthError`, says how to re-authorise) from a spent quota (`QuotaExceeded`). The
  Analytics API's rules could not be checked where this was built (developers.google.com is
  not reachable from there), so `youtube/probe.py` asks the real API which report shapes work
  and the pull is to be written from its printout, not from memory.
