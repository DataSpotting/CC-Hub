# Cutover: from the three old stacks to the hub

The operator does this, on the home server, when ready. Nothing here changes the old
repositories, and nothing deletes the old stacks' data. Until the last step, **rolling back means
stopping the hub and starting the old stacks again** ([Rolling back](#rolling-back)).

| Old stack | Where | Containers | Becomes |
|---|---|---|---|
| posting | `/srv/stacks/posting`, data in `/srv/data/posting` | mysql, app, nginx, cloudflared | the hub's root (`/`) |
| curator | `/srv/src/CC-NewsCurator/deploy/docker`, data in `/srv/data/curator` | curator (on `192.168.1.208:8001`) | `/curator` |
| metrics | `/srv/src/CC-CypherMetrics/deploy/docker`, its database inside posting's MySQL | metrics, web (on `:8002`) | `/metrics` |

The hub takes `192.168.1.208:8001`, the curator's old address. Bookmarks to the curator need
`/curator` added; the metrics dashboard moves from `:8002` to `:8001/metrics`. Posting is no longer
at `https://post.cypherreport.com`: only on the home network and WireGuard.

Plan about an hour. Most of it is the old stacks stopped, so pick a time with no post due. A post
that falls due while everything is down goes out when the hub starts, if it is less than
`MISFIRE_GRACE_HOURS` (2 by default) late, and is skipped after that, as on any restart.

## Before the day

Any time beforehand, with the old stacks running as they are:

1. **Back up everything, as usual** (each old README's "Backups"): posting's MySQL dump, the
   metrics dump, the curator's `backup-copy.db`, `/srv/data/posting/media`, `/srv/data/curator`,
   and the env files: `/srv/stacks/posting/app.env` and `mysql.env`,
   `/srv/stacks/curator/curator.env` and `/srv/stacks/metrics/metrics.env`. Copy them off the
   server.

2. **Set up R2** ([deploy/docker/README.md, R2](../deploy/docker/README.md#r2)). Without it the
   hub can send Threads text but no Threads or Instagram photos: the old posting app served those
   through the tunnel, and the hub has none.

3. **Lay out the hub** (README steps 1 and 2): the directories, the clone at `/srv/src/CC-Hub`,
   `postgres.env`, and `hub.env` written from the old files as below. Build the image
   (`docker compose build app`). Do not start anything yet.

4. **Rehearse** ([below](#rehearsal)): the import into a copy of the hub that cannot reach the
   internet, while the old stacks keep running. It shows what the import keeps and leaves behind
   before it matters.

### `hub.env` from the old settings

Start from `/srv/src/CC-Hub/.env.example` and carry these over **exactly as they are**. Two of
them are keys to data the import copies; new ones would lock it away for good.

| From | Settings |
|---|---|
| posting `app.env` | **`CREDENTIAL_ENCRYPTION_KEY`** (the platform tokens are encrypted with it), `ADMIN_PASSWORD_HASH` (the hub's one password: posting's), `SESSION_SECRET`, `APP_TIMEZONE` (`America/Chicago`), `GIPHY_API_KEY`, `GIPHY_RATING`, the `LOGIN_*`, `MISFIRE_GRACE_HOURS`, `SCHEDULER_*`, `MAX_UPLOAD_MB`, `POST_PLATFORMS`, `LINK_*_PLATFORMS`, and posting's `OLLAMA_*` only if the curator has none |
| `metrics.env` | **`METRICS_SECRET_KEY`** (the metrics vault and the YouTube grant), `YOUTUBE_CLIENT_ID`, `YOUTUBE_CLIENT_SECRET`, `YOUTUBE_REFRESH_TOKEN`, `PULL_TIME`, `PULL_RETRY_MINUTES` |
| `curator.env` | `OLLAMA_URL`, `OLLAMA_MODEL`, `DRAFT_MODEL`, `EMBED_MODEL`, `OLLAMA_TIMEOUT_SECONDS`, `READER_URL`, `READER_TOKEN`, `NEWSAPI_*`, `GOOGLE_*`, `TREND_SOURCES`, `MASTODON_INSTANCE`, the thresholds, `SCORE_*`, `COLLECT_INTERVAL_MINUTES`, `PRUNE_AFTER_DAYS`, `SUGGEST_THRESHOLD`, `DRAFTS_PER_CYCLE` |
| new | `DATABASE_URL`, `DATABASE_PASSWORD`, `ALLOWED_HOSTS=192.168.1.208:8001`, `R2_*`, `DRY_RUN=false`, `METRICS_URL=/metrics` |

Where the same name was in two files with different values (`OLLAMA_MODEL`, `READER_*`,
`APP_TIMEZONE`), the curator's Ollama settings and posting's zone win. Posting's A/B wording and
meme ideas now use `DRAFT_MODEL`.

Leave these out. They were for the HTTP between the apps, the tunnel or the old logins, and the
hub ignores them if they stay: `PUBLIC_BASE_URL`, `CURATOR_API_TOKEN`, `METRICS_API_TOKEN`,
`POSTING_API_TOKEN`, `CURATOR_ORIGIN`, `DROPLET_URL`, `DROPLET_PUBLIC_URL`, `DROPLET_*`,
`CURATOR_PASSWORD_HASH`, `CURATOR_SESSION_SECRET`, `CURATOR_ALLOWED_HOSTS`, `CURATOR_HOST`,
`CURATOR_DB_PATH`, `METRICS_PASSWORD_HASH`, `METRICS_SESSION_SECRET`, `METRICS_ALLOWED_HOSTS`,
`METRICS_DB_*`, `POSTING_URL`, `CURATOR_URL`, `MEDIA_ROOT`, `CURATOR_DATA_DIR`, `APP_HOST`,
`APP_PORT`.

**`DRY_RUN` stays `false`.** In dry run a post that falls due is "sent" to nobody and marked
posted, so it would quietly use up real scheduled posts. The rehearsal is where the hub is
checked with nothing able to go out.

## Rehearsal

On the server, with the old stacks still running. It uses the restore-test stack (project
`hub-restore`: the app and PostgreSQL on internal networks only, nginx on `127.0.0.1:8081`) plus
the import override, with **today's** dumps in place of the final ones.

```bash
# Today's dumps (the commands are each old README's backup commands)
mkdir -p /srv/data/hub/import
cd /srv/stacks/posting
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction social_media_posting' | gzip > /srv/data/hub/import/posting.sql.gz
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction cypher_metrics'       | gzip > /srv/data/hub/import/metrics.sql.gz

# A throwaway copy of the hub
export HUB_SRC=/srv/src/CC-Hub RESTORE_DIR=/srv/data/hub-rehearsal
mkdir -p $RESTORE_DIR/postgres $RESTORE_DIR/media $RESTORE_DIR/curator
cp /srv/stacks/hub/hub.env /srv/stacks/hub/postgres.env $RESTORE_DIR/
touch $RESTORE_DIR/hub.dump          # the restore test's dump: not used here, but mounted
chown 999:999 $RESTORE_DIR/postgres
chown -R 10001:10001 $RESTORE_DIR/media $RESTORE_DIR/curator

cd /srv/src/CC-Hub/deploy/docker
rh() { docker compose -f compose.restore-test.yaml -f compose.import.yaml "$@"; }
rh build app
rh up -d --wait postgres legacy-mysql
rh run --rm --no-deps app alembic upgrade head
rh run --rm --no-deps app python scripts/import_legacy.py \
    --posting mysql://root@legacy-mysql/social_media_posting \
    --metrics mysql://root@legacy-mysql/cypher_metrics \
    --curator /import/curator/curator.db \
    --posting-media /import/posting-media \
    --curator-data /import/curator
rh rm -sf legacy-mysql
docker compose -f compose.restore-test.yaml up -d --wait
```

The curator is read while it runs: the import copies `curator.db` and its `-wal` first and reads
the copy, so the live file is never opened.

**Read the import's report.** Each table with its row count; "left behind" lists old columns the
hub has no place for (posting's `is_recurring` is expected), "skipped" an old table the hub
does not have, and "NUL characters dropped" counts text PostgreSQL could not store. A **BROKEN
LINK** (a row naming another that is not there) rolls the whole import back; that is a finding,
not something to force past. `--keep-broken-links` commits anyway, and is for after you have
looked.

**Then check the copy** (this must fail with a name-resolution error):

```bash
docker compose -f compose.restore-test.yaml exec -T app python -c "import urllib.request; urllib.request.urlopen('https://example.com', timeout=5)"
```

From the server's own browser, or an SSH tunnel (`ssh -L 8081:127.0.0.1:8081 server`), open
`http://localhost:8081` and log in with posting's password:

- Posting: the dashboard, Scheduled (every pending post, at its time), Calendar, Quotes, Results,
  Settings (each platform shows its credentials: proof `CREDENTIAL_ENCRYPTION_KEY` is right).
- `/curator`: Articles (`?days=0`), Sources, Ratings, Posts with their drafts and their photos.
- `/metrics`: the dashboard and Admin (the saved keys read back: proof `METRICS_SECRET_KEY` is
  right).

Nothing can be sent from it. Remove it when done:

```bash
docker compose -f compose.restore-test.yaml down
rm -rf /srv/data/hub-rehearsal /srv/data/hub/import/*.sql.gz
```

This rehearsal was run end to end where it was written, on fake data: the import, the isolated
hub serving its pages, the rows in, the way out closed.

## The day

### 1. Stop the old apps, and take the final copies

```bash
# The old apps stop; posting's MySQL keeps running for the dumps.
cd /srv/stacks/posting && docker compose stop app nginx cloudflared
cd /srv/src/CC-NewsCurator/deploy/docker && docker compose stop
cd /srv/src/CC-CypherMetrics/deploy/docker && docker compose stop

# The final dumps, from data nothing is writing any more.
mkdir -p /srv/data/hub/import
cd /srv/stacks/posting
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction social_media_posting' | gzip > /srv/data/hub/import/posting.sql.gz
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction cypher_metrics'       | gzip > /srv/data/hub/import/metrics.sql.gz
docker compose stop mysql
```

Copy the two dumps and `/srv/data/curator/curator.db` (with `curator.db-wal` if there is one) off
the server too: they are the last state of the old apps. The curator was stopped cleanly, so its
`curator.db` is complete. The import reads it in place, from a copy, and never writes to it.

Turn off the old stacks' backup cron lines now (posting's dump, the curator's `backup-copy.db`,
the metrics dump), or they will fail every night.

### 2. Import

```bash
cd /srv/stacks/hub
hi() { docker compose -f compose.yaml -f /srv/src/CC-Hub/deploy/docker/compose.import.yaml "$@"; }
hi up -d --wait postgres legacy-mysql
hi run --rm --no-deps app alembic upgrade head
hi run --rm --no-deps app python scripts/import_legacy.py \
    --posting mysql://root@legacy-mysql/social_media_posting \
    --metrics mysql://root@legacy-mysql/cypher_metrics \
    --curator /import/curator/curator.db \
    --posting-media /import/posting-media \
    --curator-data /import/curator \
    --dry-run
```

The dry run reads everything, checks the links and rolls back. If its report matches the
rehearsal's, run the same command without `--dry-run`, then:

```bash
hi rm -sf legacy-mysql
```

The import refuses a hub database that already holds rows, so it cannot run twice over itself.
To start the import again, stop the hub, empty `/srv/data/hub/postgres` and go back to
`alembic upgrade head`. If only the file copy was interrupted, rerun the command: a file already
there with the same size is skipped. Do **not** run `python -m hub.curator seed`: the curator's
sources and topics come with the import.

### 3. Start the hub

```bash
cd /srv/stacks/hub
docker compose up -d --wait
docker compose logs -f app        # Ctrl-C to stop following
```

Check (README, "Check from the server"): `/login` 200, a wrong Host 403, Ollama reachable from
the app with the PC on. From a phone **off Wi-Fi and off WireGuard**, `http://<your public
address>:8001` must not answer; on WireGuard, `http://192.168.1.208:8001` must.

Then, logged in:

- **Posting**: Scheduled shows every pending post. Settings → each platform → Test connection.
  Threads and Instagram no longer say photos need R2.
- **Curator** (`/curator`): Articles, Sources, Ratings. On Posts, a sent post's status reads back
  from posting (Refresh), and the Make a meme button opens Compose and hands the picture back.
- **Metrics** (`/metrics`): the dashboard with its history; Admin → Pull now finishes without
  errors.
- **The PC**: Catch up (or Score now on one article) uses the GPU (`ollama ps` on the PC shows the
  model), and a summary reads a paywalled article through the page reader.

### 4. Backups for the hub

Add the hub's nightly `pg_dump` and the weekly cleanup (README, "Day to day"). Run the dump once
by hand and check the file is not empty.

## Watch over the next days

- **The first scheduled post** goes out on time, and **the first Threads and Instagram photo
  posts** (R2 has only run against fakes). In Cloudflare, the bucket should be empty a minute
  after each.
- **The first curator cycle** (collect, trends, prune) and the first scoring window with the PC on.
- **The first metrics daily pull** and its YouTube part (`PULL_TIME`).
- **The 1-day engagement readings** of posts made through the hub.
- **The first nightly backup**, and once a month the restore test (README).

## Rolling back

Until the old stacks are removed, going back is starting them again. They and their data were only
stopped, and the hub never wrote to them.

```bash
cd /srv/stacks/hub && docker compose down          # frees 192.168.1.208:8001 for the curator
cd /srv/stacks/posting && docker compose up -d --wait
cd /srv/src/CC-NewsCurator/deploy/docker && docker compose up -d
cd /srv/src/CC-CypherMetrics/deploy/docker && docker compose up -d
```

Turn the old backup cron lines back on. **Anything done in the hub since the cutover is not in the
old apps**: posts it sent, drafts, ratings, readings. Note what was posted before going back, or
the old apps may send a post the hub already did (a scheduled post the hub sent is still pending
in the old posting database). Cancel those there first.

## After a few weeks, once the hub has proven itself

- In Cloudflare Zero Trust, remove the tunnel's public hostname `post.cypherreport.com`, then the
  tunnel itself, and its DNS record if it is left behind. Until then the old tunnel is stopped
  but defined.
- Remove the old stacks' containers (`docker compose down` in each; the data directories stay
  until you delete them yourself, after a last backup).
- Whether to archive CC-SocialPosting and CC-CypherMetrics on GitHub is the operator's call.
  CC-NewsCurator carries on as the standalone edition.
