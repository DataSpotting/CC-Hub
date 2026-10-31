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
- Probe round 1 against the real channel (2026-10-30) found: Data API calls all work; Analytics
  `video,day` is refused with no filter but accepted with `filters=video==id1,id2` (rows are
  sparse: days with no activity are simply absent); `creatorContentType` works alone with the
  values `shorts` / `videoOnDemand` (lowercase camel, not SHORTS) but `video,creatorContentType`
  is refused; traffic-source *types* work per video, referring-site detail works per video as a
  window total but is refused with `day` (so attribution cannot be a daily series); 90 days of
  daily data in one request is fine. Channel: 423 videos, 499 subscribers, most clips are
  under 3 minutes, so duration alone cannot tell a Short. Round 2 (`probe 2`) tests batch size,
  Shorts per video, retention, referrer windows and history depth.
- Probe round 2 (2026-10-30): 200 video ids in one `video,day` request work (config default 100);
  `video,creatorContentType` works WITH a video-id filter (rows only for videos that had views);
  the `creatorContentType` filter value is lower-case `shorts`; retention is `elapsedVideoTimeRatio`
  with `audienceWatchRatio` and `relativeRetentionPerformance`, filtered `video==X;audienceType==ORGANIC`
  (100 points); referrers and search terms are period totals only; impressions/CTR are not in the
  API (Studio only). Month-dimension reports need month-aligned dates.
- The YouTube pull (`youtube/puller.py`, tests with a fake Google that refuses what Google refused):
  every run lists all uploads and reads each video's lifetime public counts into a *cumulative*
  snapshot (`source_ref youtube:stats:<video>:<day>`, the growth series). Daily Analytics rows
  (`basis daily`, `youtube_item_snapshot`) are read in batches of ids and the last
  `YOUTUBE_REREAD_DAYS` are re-read and overwritten; the first run goes back to the channel's
  creation in 180-day windows, resumable (`pull_cursor` `daily_through`). Days Google omits are
  absent, never stored as zero. Shorts come from `creatorContentType` for new or changed videos;
  duration cannot tell (Shorts run up to 3 minutes). Traffic sources, referring sites, search terms
  and retention are lifetime figures hung on that day's cumulative snapshot, only for videos whose
  views moved plus any never looked at, at most `YOUTUBE_DETAIL_MAX` a run, retention at most
  weekly. `account.timezone` for YouTube is left NULL: which zone Google's days use has not been
  checked against Studio. A quota or sign-in failure stops the run and leaves it unmarked; one
  video's refused detail is skipped. The daily loop gives each source its own "done today" marker.
- First real pull (2026-10-30/31): 442 videos stored and classified, but 58 of 60 detail lookups
  failed `HTTP 500 FIELD_UNKNOWN_VALUE` and one daily request `HTTP 500 internalError`, and the log did
  not say which query. Cause not yet proven; the likely one is `maxResults=200` on the referrer and
  search-term reports (the probe used 25; they are top-25 reports), so those now send `top=25`
  and are never paged. Hardening since: the client retries 500/502/503/504 (`RETRY_DELAYS`) and
  every `YouTubeApiError` carries the request that caused it; each detail query is isolated so a
  refused one keeps the video's other data (`report.skipped[video] = "referrers: HTTP ..."`); a
  daily batch that keeps failing is halved to find the one video Google cannot do, which is left out
  (`"<id> (daily)"`) and the cursor stays behind that window so it is read again; numbers are rounded
  to their column's scale before insert (MySQL warns on every extra digit). `probe 3 <video id>` runs each
  detail query several ways to settle which shape Google refuses.
- Second real run: YouTube reports a day's likes net of removals, and a day in 2021 came back as
  -1; the unsigned `likes` column refused it (MySQL 1264), the error was not a `YouTubeError`, and it
  ended the whole process, so Docker restarted it every minute and repeated the Google calls. Fixed
  three ways: migration 0006 makes the daily-report counts signed; a row, video or detail lookup the
  database refuses is skipped and named (`report.skipped`, inside a savepoint) instead of stopping the
  step; and `run.pull`/`pull_youtube` catch any exception so no source can end the loop. Never let
  one source's failure restart the container.
- Third real run (code 293f565, 2026-10-31) finished every step: 442 videos, 7,977 daily rows,
  441 classified, 60 of 60 detailed, no detail query refused, no daily batch skipped. So the
  `FIELD_UNKNOWN_VALUE` 500s were the referrer/search-term reports asked for 200 rows: the only
  change to those queries was `maxResults` 200 -> 25 (`top=25`), and 58 of 60 failing the same way
  was not momentary. (Retries were not logged then; they are now, `Google answered HTTP ...; retry`.)
  One row refused: a day's `averageViewPercentage` at or above 10,000% (a short Short looped;
  xTFr6KH39G8, 2026-07-07) overflowed DECIMAL(6,2). Migration 0007 widens it; a refused row's warning
  now shows what Google sent. A refused row does not hold the cursor back, so it is fetched again
  only by `python -m cypher_metrics.pull youtube --from <day>` (re-reads daily numbers from that day,
  this run only; the cursor never moves back).
