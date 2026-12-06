# CC-CypherMetrics on the home server

Runs beside the posting stack, in Docker, as two containers from one image:

- `metrics` pulls the posting app's readings and YouTube once a day into its own database on
  the posting stack's MySQL. It publishes no port. It joins two internal networks the posting
  stack creates (`posting-db` for MySQL, `posting-api` for the posting app) and its own
  `egress` to reach Google.
- `web` is the dashboard and admin page, at <http://192.168.1.208:8002>, reachable from the
  home network and over WireGuard (like the curator on 8001), always behind a password.

| On the server | What |
|---|---|
| `/srv/src/CC-CypherMetrics` | this repository (next to the posting and curator code) |
| `/srv/stacks/metrics/metrics.env` | the settings, secrets included (chmod 600) |

The container runs as uid 10002 on a read-only root, with every capability dropped. It
writes only a heartbeat file to a memory-backed `/tmp`; no host directory is mounted.

Time is **Central** (`APP_TIMEZONE=America/Chicago`, CST in winter and CDT in summer;
not a fixed UTC-6). The pull runs at `PULL_TIME` (05:00) in that zone, which is after
the posting app's own 03:00 pass. Set the same zone in the posting app's `app.env`.

## 1. The posting stack first

It must be up, on the version that has `/api/export/*` and the `posting-db` network
name (`git pull`, then `docker compose up -d` in the posting stack). In its `app.env`:

```
METRICS_API_TOKEN=<a long random value, different from CURATOR_API_TOKEN>
```

(`python scripts/gen_secrets.py` prints one.) Recreate the app:
`docker compose up -d --force-recreate app`.

## 2. The database

The MySQL image makes only the one database from `mysql.env`, on its first start, so this
one is made by hand, once, in the **posting** stack folder. Choose a password without `'`
or `\` (and put the same one in `metrics.env`):

```bash
cd /srv/stacks/posting
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot' <<'SQL'
CREATE DATABASE cypher_metrics CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'metrics'@'%' IDENTIFIED BY 'CHANGE-ME';
GRANT ALL PRIVILEGES ON cypher_metrics.* TO 'metrics'@'%';
SQL
```

The user can touch only that database. `ALL` is for the migrations, which create tables.

**Backups.** The posting stack's nightly dump covers `social_media_posting` only. Add this
database to it:

```bash
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction cypher_metrics' | gzip > metrics-$(date +%F).sql.gz
```

## 3. The settings and the first start

```bash
sudo mkdir -p /srv/stacks/metrics && sudo chown "$USER": /srv/stacks/metrics
git clone https://github.com/DataSpotting/CC-CypherMetrics.git /srv/src/CC-CypherMetrics
install -m 600 /srv/src/CC-CypherMetrics/deploy/docker/metrics.env.example /srv/stacks/metrics/metrics.env
nano /srv/stacks/metrics/metrics.env     # METRICS_DB_PASSWORD, POSTING_API_TOKEN
cd /srv/src/CC-CypherMetrics/deploy/docker
docker compose up -d --build
docker compose logs -f metrics
```

On start it applies any new migrations, then pulls straight away if today's pull is
missing (a restart after 05:00 catches up; one after a pull does not repeat it), then
sleeps to the next 05:00. A failed pull is retried hourly until it works.

Look for `Pulled: posts N, readings N, follower days N`. A wrong token shows as
`Pull failed: /api/export/ping: HTTP 401`; the API switched off shows as `503`.

## YouTube

Needs a Google Cloud project with the **YouTube Data API v3** and **YouTube Analytics API**
enabled, an **OAuth client of type "Desktop app"**, and the consent screen published to
*Production* (in *Testing*, Google expires the refresh token after 7 days).

1. **On your own computer** (it opens a browser), with any Python 3:
   `python youtube_auth.py` (the file is `scripts/youtube_auth.py` in this repo). It asks
   for the client ID and secret, then prints three lines.
2. Put those three lines in `/srv/stacks/metrics/metrics.env`.
3. On the server: `git pull`, then `docker compose up -d --build` (this adds the stack's own
   `egress` network, which the container needs to reach Google).
4. **Probe** what Google allows for your channel (read-only; the printout has no secrets):
   `docker compose run --rm metrics python -m cypher_metrics.youtube.probe`

5. Once the probe works, the daily pull takes over: the service pulls YouTube along with the
   posting app at `PULL_TIME`. The first run reads every video, goes back to the channel's
   creation for the daily numbers, and looks at up to 60 videos' traffic sources and retention;
   the rest follow over the next days. Pull it now with
   `docker compose exec metrics python -m cypher_metrics.pull youtube`.

If Google ever revokes access, the log says so and tells you to repeat steps 1-3. A wrong
client ID or secret is reported separately and needs only the settings file fixed.

## The dashboard

The `web` service. It will not start without a password, so set one first. **On the
server** (it asks for the password twice, shows nothing as you type, and writes three lines
into the settings file itself, so no secret is printed):

```bash
sudo python3 /srv/src/CC-CypherMetrics/scripts/dashboard_setup.py /srv/stacks/metrics/metrics.env
```

Make sure `metrics.env` also has `METRICS_ALLOWED_HOSTS=192.168.1.208:8002` (the address
exactly as in the browser's address bar; the page refuses any other, against DNS
rebinding). Then `docker compose up -d --build` and open <http://192.168.1.208:8002>.
Running the script again changes the password and logs every browser out; it never
replaces `METRICS_SECRET_KEY`, which keys saved on the admin page need.

- **Overview**: YouTube views, watch time and subscribers for a period (vs the period
  before), views per day split Shorts/videos, the top videos, and the posting app's follower
  counts. YouTube's period ends on the last day Google has reported (usually yesterday).
- **Videos**: every upload, by views in the period or lifetime; each video's page has its
  daily views, traffic sources, referring sites, search terms and retention curve (these
  arrive 60 videos a day at first).
- **Posts**: everything the posting app's Analytics page did, moved here: totals against the
  period before, interactions (or views, reach...) by the day posts went out, platforms and post
  types by score (a post's interactions against what is usual on its platform), the best-times
  heatmap, emotions and tone, "what works", hashtags and Threads topics, the words in your best
  posts, and the posts themselves with why each did well. Click a bar, a heatmap cell, a word
  or a tone to narrow the whole page to it; the chips at the top undo it.
- **Weekly brief**: each Monday-to-Sunday week, worked out when you open it: the headline,
  what to try, the best posts and why, and what stood out.
- **Admin**: each pull's steps and errors, **Pull now** (the puller starts it within a
  minute), what is stored, and **Keys**: replace the YouTube sign-in or the posting token
  without editing files. A key is checked with Google or the posting app before it is saved,
  stored encrypted with `METRICS_SECRET_KEY`, and used instead of `metrics.env`'s from the
  next pull. It is never shown again; a fingerprint (first 12 characters of its SHA-256)
  tells keys apart. "Remove the keys saved here" goes back to `metrics.env`'s.

- **Eras**: name the stretches of the channel's life (eras, e.g. "Launch", "Dormant",
  "Revival") and the quiet gaps (breaks). They shade the Overview chart, can be picked instead
  of a period on Overview and Videos, and are compared side by side (views a day, uploads,
  watch hours, subscribers, Shorts' share). Labels only: changing one changes no data.

Login: one password, a cookie that lasts 30 days, 5 wrong tries per address (20 in all) per
15 minutes. **It stays on the home network and WireGuard** (the operator's decision: it is for
one person who always has their phone). It is never routed through the Cloudflare tunnel.

## Updating to the analysis move (posting app first)

The Posts page needs a little more of each post than the metrics app used to keep, and Facebook
and Instagram reach, which only a newer posting app sends. So update the **posting app first**,
then this one. The update's migration (0010) makes the next pull read every post and reading
once more to fill the new columns; press **Pull now** for the posting app on the Admin page
rather than waiting for 05:00. If this app was updated first, run
`docker compose exec metrics python -m cypher_metrics.pull posting --reread` once the posting
app is updated.

## Day to day

| | |
|---|---|
| Logs | `docker compose logs --tail 100 metrics` (the dashboard: `... web`) |
| Dashboard | <http://192.168.1.208:8002> |
| Change the dashboard password | `sudo python3 /srv/src/CC-CypherMetrics/scripts/dashboard_setup.py /srv/stacks/metrics/metrics.env`, then `docker compose up -d --force-recreate web` |
| Pull now | `docker compose exec metrics python -m cypher_metrics.pull` |
| Re-read YouTube's daily numbers from a day (rows an older run could not store) | `docker compose exec metrics python -m cypher_metrics.pull youtube --from 2026-07-01` |
| Change a setting or token | edit `metrics.env`, then `docker compose up -d --force-recreate` (`restart` does not re-read it) |
| Update | `git pull` in `/srv/src/CC-CypherMetrics`, then `docker compose up -d --build` |
| Is the loop alive | `docker compose ps` (healthy = the heartbeat is under 3 minutes old) |
| Did the pulls work | `reading_run` in the database: one `posts`, `engagement`, `followers` row per pull, with `status` and `error` |

Rotating the posting token: change it in the posting `app.env` and in `metrics.env`, then
recreate both containers. Until both match, the pull fails with 401 and retries hourly.
