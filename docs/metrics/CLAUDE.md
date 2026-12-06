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
- The dashboard (`cypher_metrics/web/`, its own container `web`, 192.168.1.208:8002, home network
  and WireGuard like the curator's 8001; the operator's decision: never through the Cloudflare tunnel,
  it is for one person who always has their phone) never runs without a login: `auth.py` is the curator's
  `curator/auth.py` copied (scrypt hash written `scrypt:n:r:p:salt:hash`, HMAC-signed 30-day cookie
  over a fingerprint of the hash, throttle 5 per address / 20 in all per 15 min), and
  `Settings.web_problems` refuses to start without a hash and a 32+ character session secret. The
  hash and secrets are written into metrics.env by `scripts/dashboard_setup.py`, run with the
  server's own python3 (standard library only; it never replaces `METRICS_SECRET_KEY`). Host
  must be local or in `METRICS_ALLOWED_HOSTS`, and a POST's Origin must match it (DNS rebinding,
  cross-site forms); a CSP allows only same-origin scripts. The web process and the puller talk
  only through the database: keys saved on the admin page (`vault.py`, table `app_secret`,
  Fernet with `METRICS_SECRET_KEY`, checked against Google / the posting app before saving,
  shown only as a 12-hex SHA-256 fingerprint) are read before every pull and used instead of
  metrics.env's; "Pull now" writes `pull_request`, which the run loop checks every minute while
  it waits (`run.take_requests`). Charts are server-drawn SVG stretched to their box with HTML
  labels over it, a hover script (`static/charts.js`, names via textContent) and a table view;
  colours are the dataviz reference palette's first two slots (Shorts blue, videos orange),
  validated light and dark. YouTube's period ends on the last day Google reported; a day it left
  out counts as zero in a total; "subscribers from videos" is the sum of the per-video
  `subscribersGained - subscribersLost`, not the channel's whole change.
- Eras and breaks (`eras.py`, table `era`, the Eras page) are set by the operator, never hard-coded,
  and are labels applied when a page is drawn: no reading refers to one. Eras may not overlap
  eras, nor breaks breaks (so "which era was this day in" has one answer); a break may sit inside
  an era; no end date means still going. `?era=<id>` makes an era the window on Overview and Videos
  (`queries.era_window`, cut to the days that have numbers; its "before" is the same number of days
  just ahead of it). The chart draws breaks as a grey wash and eras as a neutral strip under the
  axis on the chart's own points (`LineChart.span` reaches half a step past each end so
  neighbours meet), never in a series colour, with a legend list that is the phone's only label.
- Static files are linked through `static_url()` (`?v=<mtime>`), as in the curator, so an update
  never leaves the browser on an old stylesheet. A pull step a killed process left `running` is
  marked `interrupted` when the puller next starts (`run.mark_interrupted`).
- **Each app has one job** (the operator's decision, 2026-11-01): the posting app posts and reads
  each post's numbers (it holds the keys) and reports posting problems on its Results page; the
  curator finds and drafts news; this app does all the "how am I doing, what should I change"
  analysis, on daily data, with no alerting yet. The three link to each other (`POSTING_APP_URL`,
  `CURATOR_APP_URL` here; blank hides a link).
- The posting app's Analytics page, its weekly digest and its emotion word list moved here
  (`insights/`): `text.py` and `emotions.py` began as its `post_insights.py` and `emotions.py`,
  `posts.py` as its `metrics_service.py` reading this database's copy instead
  (latest reading per post, NULL is not zero, threads count whole, removed / dry-run / id-less
  posts left out; the score has changed since, see the 2026-11-05 entry), and the
  page is server-rendered with cross-filters as links (each widget leaves out its own filter).
  One heatmap only, here. The weekly brief (`brief.py`, `/brief`) was rebuilt from scratch, not
  carried over: it is worked out when opened, never stored (a week settles once its posts are 30
  days old), and has no posting-failure parts (those are the posting app's). Not built yet, on
  purpose: a "worth a look" box for posts far below usual (throttling: not possible until engagement
  is steady, the operator's call 2026-11-05), and any alerting.
- What the analysis needs beyond the shared columns is kept per post in `posting_item` (kind of
  post with its label, content type, Threads topic, subject, photo count, the posting app's
  scheduled post id for the curator's links) and reach on `item_snapshot.reach` (Facebook,
  Instagram). Migration 0010 reset the posting cursors so the next pull reads everything once
  more (both are upserts; a reading's reach is the one column a repeat read fills in). If the
  posting app started sending reach after that pull, `pull posting --reread` does it again.
- **The posting app's `/api/export/*` is a contract both apps rely on**: add fields freely; never
  rename or remove one without changing this app in the same change.
- The NRC emotion lexicon (`insights/data/`, licence and citation beside it) is free for personal,
  non-commercial research only: this app stays private and single-user.
- Analysis update (2026-11-01): **a post sent to several platforms is one post** wherever platforms are not told apart
  (`posts.merge_cross_posts`, linked by `posting_item.scheduled_post_id`; a post made outside the app has none and stays
  alone). **Best times** are judged over a long window (`?timing=` 3/6/12 months or all, default 3), each post on its
  day-7 reading, a cell needs 3 posts, and the weekly brief uses the same (`load_timing`). Threads has no hashtag
  feature or ranking (it has one topic). The emotion read ignores the channel's own subject words (`emotions.TOPIC_WORDS`:
  NRC lists strike/rail/vote as anger). Charts add up by `?by=` day/week/month/quarter/year (follower counts take the last
  reading in the bucket, never a sum). Retention overall, length and title analyses (`insights/youtube.py`, pages `/retention`
  and `/titles`) are always per kind; YouTube `liveStream` views make a video kind `live` (existing live streams are
  reclassified when their views next change).
- Full history (2026-11-01): the posting app now loads each account back to its first post on request
  (Results → "Load full history", `history_service.py` there) and reads each old post once (its 30-day
  reading); they arrive here by the ordinary pull. "All time" on Posts starts at the first post stored
  (`queries.first_post_day`), not a fixed ten years. **Timing** (`posts.load_timing`) scores each post on
  its latest reading at 7+ days against its platform's usual *at the same checkpoint* (since 2026-11-05
  over the 90 days before the post, see below), so a backfilled 30-day count is never set against a new post's day-7 one and
  the 7/28-day windows still work; slots, days and bands are the *median* post (one viral post cannot
  win a slot). Known gap, said on the pages: follower counts exist only from when the posting app began
  recording them; platforms keep no follower history.
- **Posts update (2026-11-05, the operator's list; the posting app's Analytics page and digest are gone,
  its failed posts are a list on its Results page).** One score everywhere (`posts.score_posts`, used by
  Posts, best times and the brief): a post's latest reading at a checkpoint (1/7/15/30; timing only 7+)
  over the median of *its platform's posts from the 90 days before it at the same checkpoint*
  (`usual_before`, `BASELINE_DAYS`), whatever period is on screen; under `BASELINE_MIN` (5) posts to
  compare with is no score. `scored_posts` loads the readings that far back. **Interactions include
  saves** (Instagram only). **Nothing is called best on fewer than 10** (`text.MIN_GROUP`): What works,
  reasons, boards, type/emotion bars (greyed, `thin`), best slots/days/bands (`BEST_MIN`); heatmap cells
  still shade from 3. The day is four 6-hour bands (`text.TIME_BANDS`, 6-12-18-24). No list of posts
  (the operator reads them in the database). Added: hashtag and Threads-topic pickers (`?tag=` matches
  the hashtag only, not the bare word; the boards link to it), the interaction mix (`charts.StackChart`,
  HTML columns in the palette's first five slots, `--mix-*`, legend and table), Quotes / Saves / per
  1,000 followers on the chart, **per 1,000 followers** (`attach_followers`: the platform's count on
  the post's day, at most 7 days old; a bucket's rate is its interactions over its followers, never an
  average of rates), a thread's opening-post share (`thread_opening`, from `item_snapshot.head_*`),
  **when the interactions come in** (`pace`: per platform, the average share of a post's 30-day total by
  day 1 / 2-7 / 8-15 / 16-30, from posts read at all four; information only -- the operator ruled out
  throttling detection until engagement is steady), **how often to post** (`frequency`: a platform's
  days by 1 / 2 / 3+ posts, median score a post and interactions a day), and What works groups for the
  quote's author, the card's layout and the link (`link_label`: none / where the first went / "where not
  recorded" for posts sent before 2026-11-05). Migration 0011 adds `posting_item.author_name`,
  `card_preset`, `card_theme`, `card_layout`, `link_count`, `link_placement` and `item_snapshot.head_*`,
  and resets the posting cursors so the next pull fills them (a repeat read COALESCEs `head_*` like
  reach). The brief adds the best Threads topic and the week by feeling.
- **Shares of a video (2026-11-05).** The posting app exports each post's `link_urls` (its own links,
  wherever they went, plus URLs in its text); the puller finds YouTube ids in them and in the text
  (`puller.youtube_ids`: youtu.be, watch?v=, /shorts/, /live/, /embed/) and keeps them in
  `posting_video_link` (migration 0012), replaced on every read of the post. A video's page lists the
  days it was shared (platforms, links to the posts) with its views in the 3 days before and that day and
  the 2 after (`queries.around`; "so far" until Google has reported them), and the chart marks those days
  with a neutral dashed line and a note in the tooltip. Said on the page: correlation, not cause.
- **Probe round 4** (`probe 4`, not yet run against the real channel): engagedViews (by day, per video,
  by content type), subscribedStatus, country, deviceType, ageGroup/gender and traffic-source types by
  day, each for the channel, by day and for a few videos. Nothing from it is pulled yet: the pull is to
  be written from its printout, as before. YouTube now counts every start or replay of a Short as a view,
  so Shorts views across that change are not like for like; mark the date as an era once confirmed
  (eras are never hard-coded) and use engagedViews if the probe shows it works.
- **Thumbnail impressions and click-through (2026-11-09)** come from the YouTube *Reporting* API's
  reach report `channel_reach_basic_a1` (`youtube/reporting.py`, the pull's last step `reach`), since
  the Analytics API has neither. The pull makes one reporting job on its first run (or uses one already
  there) and keeps its id in `youtube_report_job`; Google then writes a CSV a day, history starting
  about when the job was made, so it was made before anything uses it. Each file is imported once,
  oldest written first (`youtube_report_file`), so a day Google writes again is replaced by its newer
  file. Rows are read by column name and added up per video and day, the rate weighted by impressions
  (clicks over impressions): `item_snapshot.impressions` on the video's daily row and
  `youtube_item_snapshot.impressions_ctr` (migration 0013, a share 0..1). A day with impressions and no
  views gets a daily row with `views` NULL, which is why the channel's and a video's reported span
  count only rows with views. The step never stops the pull (a report Google will not give, or a file
  it cannot read, is a warning in `report.skipped`), or the whole pull would repeat hourly; a file not
  read is tried again next run. The CSV's columns were written from Google's documentation, not from
  the real channel: `probe 5` prints the report types, the job and the newest file's first rows, to
  be checked after the first file arrives. Titles and Retention gain "Clicks" (needs `MIN_IMPRESSIONS`,
  200) and the Videos list and a video's page show both.
- **The curator's context for each news post (2026-11-09, `curator_client.py`, `curator_puller.py`,
  migration 0015)**: a third source, pulled daily like the others from the curator's read-only
  `/api/export/posts` (its `METRICS_API_TOKEN`, here `CURATOR_API_TOKEN`, also savable on the admin page;
  `CURATOR_URL` is its Docker name on `posting-api`). Every post is read every day (a rating can come long
  after the post): `curator_post` keyed by the posting app's scheduled post id, joined to the posts through
  `posting_item.scheduled_post_id`, reasons one row each in `curator_rating_reason`. A post the curator no
  longer lists keeps its last row. The posting app's `news_source` lands in `posting_item.news_source`.
  The Posts page's What works gains the story's groups (`text.story_values`, news posts only): your
  rating, the outlet and its factual band, the story's topic, shared link / summary / commentary, how soon
  after the story it went out, and your words or the model's; a post that is not news has none of them,
  so it is in none of those groups.
- **Shows (2026-11-09, `shows.py`, the Shows page, migration 0014)** say which of the channel's shows a
  video belongs to. Like eras they are labels applied when a page is drawn, set by the operator, never
  hard-coded: the four shows on the website's About page are seeded with no hashtag or playlist. A
  video's show is the show whose hashtag is in its latest stored description, the *rarest* such
  hashtag across the channel winning (a channel-wide tag like #CypherReport would otherwise claim
  everything); else a playlist the operator marked as the show's (`youtube_playlist.show_id`), the
  show with fewest such videos winning. The pull reads every playlist and its videos each run (step
  `playlists`, cheap on quota), replaces each one's membership and deletes a playlist gone from the
  channel; like `reach` it never stops the pull. The page compares the median video of each show
  within one kind, offers the hashtags found in descriptions with their counts, and the Videos list
  shows and filters by show; Titles has "Show" beside the wording groups, because a title's wording
  and its show are easily confused.
- **The opening (2026-11-09, `insights/youtube.py` `opening_hold` / `opening_table`)**: how much of the
  starting audience is still watching early on, read from the stored retention curves (no new pull):
  at the kind's early moment (`EARLY_SECONDS`: a Short at 3 s, a video at 30 s, a live stream at 60 s)
  and at 10% through, read between YouTube's 1% points. A video too short for its moment is judged at
  10% through only. The Retention page gives the typical opening per kind, the best and weakest few
  (named only with at least ten), and how the opening goes with views in the first 28 days (rank
  correlation, from ten videos); a video's page gives its own beside the typical one.
- **Comments (2026-11-09, migration 0016, `content_comment`, `insights/comments.py`, the Comments page)**:
  one table for the posting app's comments (its `/api/export/comments`, a `comments` stream after the
  followers: new ones by cursor, then the last `COMMENTS_REREAD_DAYS` (35) of reads again, because a
  comment is read again at each of its post's checkpoints; a comment ahead of its post stops the stream,
  the usual rule; a posting app without the route answers 404, which is "not there yet", never a failed
  pull) and the channel's own (`commentThreads` with `allThreadsRelatedToChannelId`, newest first, the
  step `comments`, never stopping the pull like `reach`; the first run goes back
  `YOUTUBE_COMMENTS_FIRST_DAYS`, later runs stop two days before the newest stored, at most
  `YOUTUBE_COMMENT_PAGES` pages). Upserted by item and the platform's id. `is_owner` is the account
  itself (YouTube: the author's channel id is the channel's), kept but never counted: it only marks a
  question as answered. Whether the read-only sign-in may list comments was not checked against the real
  channel: `probe 6` asks, and a refusal is a warning in `report.skipped`. The page: questions to
  answer (a "?" or a question word first; unanswered first), most talked about, tone (the Posts page's
  VADER), common words (the channel's subject words left out) and regulars, by period and source. The
  public privacy page (website, and `docs/oauth-pages/privacy.html`) says comments are read.

- **A/B tests (2026-11-27, migration 0017, `insights/abtests.py`, the A/B tests page `/tests`)**: the posting
  app makes, compares and closes the tests (its `/tests`, `services/ab_tests.py` there: platform by platform,
  one checkpoint for every post, day 7 by preference, per 1,000 followers); this app pools the verdicts into
  lessons, the operator's split of jobs. Pulled from its `/api/export/tests` as the posting pull's last stream,
  **the whole list every run**, each test replaced with its rows (`store_test`; a test gains posts, closes,
  is left out after it is made), and one no longer listed is deleted -- only after a listing that finished.
  A posting app without the route answers 404, which is "not there yet". Relational, no JSON: `ab_test`,
  `ab_test_variant` (with `waiting`, posts still to go out), `ab_test_member` (`post_ref`, the posting
  app's published post id, no foreign key since a test can name a post not pulled yet), `ab_test_result`
  per platform ('all' for a total) and `ab_test_result_variant`. **B is the version with the change** (the
  posting app's convention), so "the change won" means B did. Each platform's result counts once; excluded
  and running tests count for nothing; ties are shown but not decided. **A lesson is called only from
  `MIN_RESULTS` (10, the Posts page's rule) decided results and a two-sided sign test at or under `P_CALL`
  (0.05)**; under that it says "too few to say" or "no clear difference yet" -- with a few hundred followers
  most single differences are noise. The typical change is the median of B over A minus one, on per-1k where
  the posting app compared on it, else raw interactions. Pooled by what changed, by what changed on each
  platform, and for wording tests by the kind of rewrite (from B's description, "new wording: as a question
  (written by …)"; a B written by hand is "own words"). "Your guesses" sets each test's written expectation
  beside its result. The change kinds' keys are the posting app's (`CHANGE_KINDS`), a contract like the export.
