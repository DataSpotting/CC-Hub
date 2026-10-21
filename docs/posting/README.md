# Social Media Automation Dashboard

Self-hosted posting to several social platforms at once, with scheduling,
quote rotation and generated quote cards. FastAPI, MySQL, plain HTML and CSS,
running in Docker on a small home server behind a Cloudflare Tunnel.

**Working now:** manual scheduled posts, the quote poster with cooldown
rotation configured from an **Automation** page, and the Pillow card generator,
posting to **Bluesky**, **Mastodon**, **Reddit**, a **Facebook Page**,
**Threads** and **Instagram**. The Meta adapters (Facebook, Threads,
Instagram) are built and unit-tested against a mocked Graph API, but
`graph.facebook.com`/`graph.threads.net` have not been reachable from any
environment this was built in, so none of the three has been exercised
against a real account yet.

**Not built yet:** video upload with Whisper transcription and FFmpeg caption
burning, X, TikTok and YouTube. See [Roadmap](#roadmap).

---

## Quick start

Needs Python 3.11+ and Docker (for the local MySQL).

```bash
git clone https://github.com/DataSpotting/CC-SocialPosting.git
cd CC-SocialPosting

docker compose up -d                  # MySQL 8 on :3307, adminer on :8081

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
.venv/bin/python scripts/gen_secrets.py     # paste the three lines into .env

.venv/bin/python scripts/init_db.py
.venv/bin/python scripts/seed_demo.py       # 20 quotes across 3 authors

.venv/bin/uvicorn app.main:app --reload --port 8080
```

Open <http://127.0.0.1:8080> and log in with the password you chose.

`DRY_RUN=true` is the default: posts run through the full pipeline, are
validated against each platform's real rules and are written to the log, but
nothing is sent. You can explore everything before touching an API key.

For the server (Docker, behind a Cloudflare Tunnel), see [deploy/DEPLOY.md](deploy/DEPLOY.md)
and [deploy/docker/README.md](deploy/docker/README.md).

---

## How it works

```
Browser ──► FastAPI ──► MySQL
               │
               ├─ APScheduler   one job per post, at its exact time
               ├─ Pillow        quote cards, rendered in a worker thread
               └─ Adapters      Bluesky · Mastodon · Reddit · Facebook · Threads · Instagram · (dry run)
```

### The scheduler does not poll

The original spec checked the database every 60 seconds. This does not poll at
all. Each pending post gets a one-shot job registered at its exact time, so a
7:10 PM post fires at **7:10:00**, and between posts the process is idle and
issues no queries. One job at 03:00 daily pulls the next day's posts into the
scheduler and sweeps for anything missed — roughly **one wake a day instead of
1,440**.

Consequences worth knowing:

- `scheduled_posts` is the only source of truth. The APScheduler jobstore is
  in memory and is rebuilt from the database at startup, so the two cannot
  drift apart.
- A post whose slot passed while the service was down still goes out if it is
  within `MISFIRE_GRACE_HOURS` (default 2). Beyond that it is marked `skipped`,
  so a reboot cannot dump a week of backlogged posts onto live accounts.
- An idle scheduler and a dead one look identical from outside, so the
  dashboard shows a heartbeat: last wake, next wake, and jobs registered.

### Posting records what actually happened

One `post_log` row per platform per attempt. The parent post's status is
derived from those rows, so a post that reached Bluesky but failed on Reddit is
recorded as `partial` — not as a success. Retries re-attempt **only** platforms
that have not already succeeded, so a retry can never double-post.

### The quote schedule is configured, not coded

The **Automation** page sets it up: how often it runs, the times of day, the
cooldown, the card shape, the author to draw from and where it posts. That
configuration lives in `app_settings` and drives a normal recurring series, so
the scheduler's model does not change — the page just owns one series and keeps
it in step.

A schedule is *(which days) × (which times)*. The days come from a picker —
every day, every N days, chosen weekdays, chosen days of the month, the nth
weekday of a month, or once a quarter — and the times from a list of slots.
The two combine, so "the third Monday of the month, at 9am and 6pm" is six
clicks rather than an expression nobody can read back.

That needs a format of its own, because **cron cannot express most of it**:

| Wanted | Cron | Why not |
|---|---|---|
| 9:00 and 12:30, nothing else | — | `0,30 9,12 * * *` is the cross-product: 9:00, 9:30, 12:00 *and* 12:30 |
| Every 3 days | — | `*/3` in day-of-month restarts each month, so it skips a beat every February |
| The 3rd Monday of the month | — | Quartz has `MON#3`; standard cron has no syntax for it |
| The last day of the month | — | Quartz has `L`; a fixed `31` skips February |
| Every Monday, the 1st and 15th, quarterly | ✓ | but only one time-of-day pattern at a time |

So patterns are stored as `@slots 09:00,12:30` for a plain daily list and
`@every month on 3rd mon at 09:00` for everything else. Rather than add a
second cron dialect, `services/recurrence.py` names the day rule outright: one
`DayRule` decides whether a date qualifies and the search walks forward a day
at a time asking it, which is the same code path for all six rules.

Cron is still accepted everywhere, and is still the right thing for a series
typed by hand on Compose. Both forms go through `next_occurrence()`.

### Filling the quote pool

Two ways in, both idempotent — re-running either adds nothing.

**Upload a CSV** on the Quotes page. Columns are matched by *header name*, so
an export from a spreadsheet or a notebook imports as it is: `quote`/`text`
for the words, `author` for who said them, optionally `source` for the book it
came from and `field` for what the author is known for. Columns it does not
recognise are ignored. Preview-only is ticked by default and reports exactly
what a real run would do. Around 5,000 rows takes about three seconds.

**Fetch from Wikiquote**, which has an API, is CC BY-SA, and permits automated
access with a descriptive User-Agent:

```bash
.venv/bin/python scripts/fetch_wikiquote.py --dry-run     # look first
.venv/bin/python scripts/fetch_wikiquote.py --field Self-Help
```

It ships with a curated list of authors mapped to fields. Wikitext is not a
data format, so the parser is deliberately timid — it takes top-level bullets,
treats the sub-bullet beneath one as the source, skips the "Quotes about"
sections that hold other people's words, and drops anything it is unsure of.

**Fetch author photos from Wikipedia** for every author who has none. Only
freely licensed images are kept (public domain, CC0, CC BY, CC BY-SA), and the
credit is stored with each photo:

```bash
.venv/bin/python scripts/fetch_author_photos.py --dry-run     # look first
.venv/bin/python scripts/fetch_author_photos.py
```

The lead image is Wikipedia's choice, so skim the Authors page afterwards; the
Remove button on a photo undoes a bad one.

### Quote rotation

Selection is least-recently-used, then least-used, among quotes whose cooldown
has expired:

```sql
WHERE status = 'active'
  AND (last_posted IS NULL OR last_posted < UTC_TIMESTAMP() - INTERVAL :days DAY)
ORDER BY (last_posted IS NULL) DESC, times_posted ASC, last_posted ASC, RAND()
```

That drains the pool evenly rather than letting a few quotes dominate. When
nothing is eligible the post is marked `skipped` with an explanation and the
dashboard warns, rather than failing or quietly reposting. Author photos rotate
by the same rule, and neither counter advances until a post has actually gone
out — so a failed send never burns a quote's cooldown.

Selection is also length-aware. A scrape runs to hundreds of characters, and
Bluesky caps a post at 300, so the rotation filters on the length of the
*posted* form — the quote, its quotation marks and the `— Author` line — using
the tightest limit among the platforms that post targets. A 400-character
quote stays available for Mastodon and Reddit and is simply never chosen for a
post that includes Bluesky.

### Times

Everything in the database is UTC. The UI renders in `APP_TIMEZONE`, and cron
expressions are evaluated there too, so `0 9 * * *` means 9am where you are and
keeps meaning that across a DST change. `app/timeutils.py` is the only place
that boundary is crossed.

---

## Layout

```
app/
  main.py          FastAPI app; the lifespan starts and stops the scheduler
  config.py        settings from .env
  models.py        the seven tables plus app_settings
  security.py      login, session cookie, Fernet credential encryption
  timeutils.py     UTC <-> display timezone, in one place
  routes/          auth · pages · posts · quotes · automation · credentials · media
services/
  scheduler_service.py   event-driven scheduling, claiming, materialising
  recurrence.py          day rules x time slots, and cron
  settings_service.py    operator-editable configuration
  automation_service.py  keeps the managed quote series in step with it
  posting_service.py     fan-out, per-platform logging, retries
  content_builder.py     ScheduledPost -> PostContent
  quote_service.py       cooldown selection and photo rotation
  quote_import.py        CSV import, columns matched by header name
  wikiquote.py           reading quotes off Wikiquote
  image_service.py       Pillow card rendering
  platforms/             base · registry · meta_graph · bluesky · facebook · mastodon
                         · reddit · threads · dryrun
  token_refresh.py       renews expiring platform tokens from the daily job
templates/ static/       Jinja2, one hand-written stylesheet, the card font
scripts/                 init_db · seed_demo · fetch_wikiquote · fetch_author_photos · meta_token · gen_secrets · cleanup · devserver
deploy/                  DEPLOY.md; docker/ (image, compose, Nginx); archive/droplet/
tests/                   581 tests against a real MySQL
```

## Adding a platform

Write one module in `services/platforms/` subclassing `PlatformAdapter`
(`name`, `verify()`, `post()`, plus `credential_fields` and any
`post_option_fields`), then add it to `ADAPTERS` in `registry.py`. The Settings
form, the Compose checkboxes, the scheduler and the logging all pick it up
from there — nothing else needs changing.

## Tests

```bash
docker compose up -d
.venv/bin/python -m pytest
```

They run against a real MySQL in a throwaway `social_media_posting_test`
database, created and dropped per run. Not SQLite: the rotation uses `RAND()`,
the schema uses native `ENUM` and `JSON`, and the scheduler's claim depends on
MySQL's `UPDATE` semantics.

```bash
.venv/bin/ruff check app services scripts
```

## Configuration

Everything in `.env`; `.env.example` documents each one. The ones that change
behaviour most:

| Variable | Default | Why you would change it |
|---|---|---|
| `DRY_RUN` | `true` | Set `false` to post for real |
| — | — | *The quote schedule's frequency, slots, cooldown, platforms and card shape are set on the Automation page, not here* |
| `APP_TIMEZONE` | `America/New_York` | Display times and cron |
| `MISFIRE_GRACE_HOURS` | `2` | How late a missed post may still go out |
| `SCHEDULER_HORIZON_HOURS` | `26` | How far ahead jobs are registered (never less than 26: refills are a day apart in local time, which is 25 hours when the clocks go back) |
| `SCHEDULER_REFILL_HOUR` | `3` | Local hour of the daily refill |
| `CREDENTIAL_ENCRYPTION_KEY` | — | Fernet key; back it up |

## Platform notes

**Bluesky** — free. Needs a handle and an app password. 300 characters, counted
as graphemes, so a family emoji is 1 and not 7. Up to 4 images, and links are
turned into clickable facets automatically. Images over the 1 MB blob limit are
recompressed rather than rejected.

**Mastodon** — free, and the least work of any platform here: no app review,
no OAuth round trip. Needs the instance URL and an access token from
Preferences → Development → New application, with the `write:statuses` and
`write:media` scopes. 500 characters on most instances, though instances
configure their own limit, so *Test connection* reports what yours allows and
an optional field overrides it. Links always count as 23 characters however
long they are. Up to 4 images, each carrying alt text. Visibility and a content
warning are per-post options. Pleroma, Akkoma and GoToSocial speak the same API.

**Facebook Page** — free, and no App Review for a Page you administer: the
Meta app stays in Development mode. Needs the Page ID and a Page token;
`scripts/meta_token.py` turns the one-hour token Graph API Explorer hands out
into one that never expires. Uploads image bytes directly, so it works without
a public URL.

**Threads** — free, no App Review: add yourself as a Threads Tester instead.
500 characters, with emoji counted by their UTF-8 bytes, so one emoji is up to
four. Text posts work anywhere; **image posts need the server**, because Meta
fetches the image from `PUBLIC_BASE_URL` rather than taking the bytes. Tokens
last 60 days and are renewed weekly by the daily job; Settings shows when, and
the dashboard warns if a renewal fails.

**Instagram** — free, same Meta app as Facebook and Threads: an Instagram
Business Account linked to the Page, and the same kind of Page access token.
No text-only post exists, so every post needs an image; cards render as
**JPEG** for exactly this reason. Meta fetches the image from
`PUBLIC_BASE_URL` like Threads, so **image posts need the server**. Capped at
100 posts per rolling 24 hours; the app treats that error as final rather than
retrying it. Unverified against a real account — see the caveat above.

Full Meta setup, from creating the developer app: [deploy/DEPLOY.md](deploy/DEPLOY.md).

**Reddit** — free. Needs a script app (client ID, secret, username, password)
and a target subreddit per post. New accounts are rate limited to roughly one
post per subreddit per ten minutes.

## Roadmap

Ordered by what it costs to get working, not by preference.

1. **Video.** Whisper plus FFmpeg on a 1 vCPU / 1 GB droplet would starve the
   web process, so this is planned as a worker on a local machine that polls
   the droplet for jobs and uploads finished files back. The `videos` table
   already exists.
2. **X/Twitter.** API v2. Writes work on the free tier but are capped at a few
   hundred a month, so the "$0 API cost" assumption only half holds.
3. **TikTok.** The Content Posting API needs an app audit before it can post
   anything publicly; unaudited apps are limited to private posts.
4. **YouTube Shorts.** OAuth plus a quota that works out to roughly six uploads
   a day.
5. **News curator.** Built in its own repository,
   [CC-news-curator](https://github.com/DataSpotting/CC-news-curator): a
   program for your own PC that collects RSS, NewsAPI and Google Trends,
   scores articles with a local Ollama model, learns from your ratings and
   drafts posts for you to approve, now or at a time you choose. Approved
   stories arrive here through a token-guarded API (`/api/curator/*`) as
   `news_link` posts, and scheduled ones wait on this app's scheduler. On Facebook and
   Threads their link goes in the first comment; see CLAUDE.md for why. Next:
   engagement metrics flowing back to the curator as training data.

Instagram is built (see Platform notes above) but still needs verifying
against a real account, since Meta's endpoints have not been reachable from
any environment this was built in.
