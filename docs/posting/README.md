# Social Media Automation Dashboard

Self-hosted posting to several social platforms at once, with scheduling,
quote rotation and generated quote cards. FastAPI, MySQL, plain HTML and CSS,
running on a single small droplet.

**Working now:** manual scheduled posts, the quote poster with cooldown
rotation configured from an **Automation** page, and the Pillow card generator,
posting to **Bluesky** and **Reddit**.

**Not built yet:** video upload with Whisper transcription and FFmpeg caption
burning, and the other six platforms. See [Roadmap](#roadmap).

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

For the droplet, see [deploy/DEPLOY.md](deploy/DEPLOY.md).

---

## How it works

```
Browser ──► FastAPI ──► MySQL
               │
               ├─ APScheduler   one job per post, at its exact time
               ├─ Pillow        quote cards, rendered in a worker thread
               └─ Adapters      Bluesky · Reddit · (dry run)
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

Posting quotes N times a day is set up on the **Automation** page: add or
remove time slots, pick the cooldown, the card shape, the author to draw from
and where it posts, then turn it on. That configuration lives in
`app_settings` and drives a normal recurring series, so the scheduler's model
does not change — the page just owns one series and keeps it in step.

Slots are stored as `@slots 09:00,12:30,18:00` rather than a cron expression,
because **cron cannot express an arbitrary set of times**. `0,30 9,12 * * *`
means the cross-product — 9:00, 9:30, 12:00 *and* 12:30 — so there is no cron
that fires at 9:00 and 12:30 and nothing else. Cron still works for series made
by hand on Compose; both forms are handled by `next_occurrence()`.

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
  scheduler_service.py   event-driven scheduling, claiming, recurrence
  settings_service.py    operator-editable configuration
  automation_service.py  keeps the managed quote series in step with it
  posting_service.py     fan-out, per-platform logging, retries
  content_builder.py     ScheduledPost -> PostContent
  quote_service.py       cooldown selection and photo rotation
  image_service.py       Pillow card rendering
  platforms/             base · registry · bluesky · reddit · dryrun
templates/ static/       Jinja2 and one hand-written stylesheet
scripts/                 init_db · seed_demo · gen_secrets · cleanup · devserver
deploy/                  systemd unit, Nginx config, DEPLOY.md
tests/                   222 tests against a real MySQL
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
| — | — | *The quote schedule's slots, cooldown, platforms and card shape are set on the Automation page, not here* |
| `APP_TIMEZONE` | `America/New_York` | Display times and cron |
| `MISFIRE_GRACE_HOURS` | `2` | How late a missed post may still go out |
| `SCHEDULER_HORIZON_HOURS` | `24` | How far ahead jobs are registered |
| `SCHEDULER_REFILL_HOUR` | `3` | Local hour of the daily refill |
| `CREDENTIAL_ENCRYPTION_KEY` | — | Fernet key; back it up |

## Platform notes

**Bluesky** — free. Needs a handle and an app password. 300 characters, counted
as graphemes, so a family emoji is 1 and not 7. Up to 4 images, and links are
turned into clickable facets automatically. Images over the 1 MB blob limit are
recompressed rather than rejected.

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
3. **Threads, Instagram, Facebook.** Meta Graph API: a Meta app, a Business or
   Creator account, and app review. Instagram will not accept uploaded bytes —
   it fetches media from a public HTTPS URL, which is why `/media/generated/`
   is public and served directly by Nginx.
4. **TikTok.** The Content Posting API needs an app audit before it can post
   anything publicly; unaudited apps are limited to private posts.
5. **YouTube Shorts.** OAuth plus a quota that works out to roughly six uploads
   a day.
6. **News curator integration.** `source='news_curator'` and
   `content_type='news_link'` are already in the schema.
