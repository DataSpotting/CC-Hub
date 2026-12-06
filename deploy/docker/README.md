# CC-Hub in Docker, on the home server

Three containers in place of the old seven:

| Container | What | Network |
|---|---|---|
| `postgres` | PostgreSQL 17 with pgvector, uid 999 | `db` (internal) |
| `app` | the hub (`uvicorn hub.main:app`, one worker), uid 10001 | `db`, `web` (internal), `egress` |
| `nginx` | in front of the app, uid 101, published on the LAN address only | `web`, `front` |

**Nothing is reachable from the internet.** nginx is published on `192.168.1.208:8001` (`HUB_BIND`),
never on `0.0.0.0`, and nothing is port-forwarded on the router. From the phone, connect WireGuard
and open `http://192.168.1.208:8001`, as for the curator before. There is no cloudflared and no
tunnel. Threads and Instagram fetch post photos from Cloudflare R2 instead ([R2](#r2)).

The app alone has a way out (`egress`): the platforms' APIs, Google News, GDELT, YouTube, R2, and
the PC's Ollama and page reader. Every container runs read-only, as a fixed non-root uid, with
`cap_drop: ALL` and nothing added back. The app writes only under `/data/media`, `/data/curator`
(volumes) and `/tmp` (a tmpfs).

| File | For |
|---|---|
| `compose.yaml` | the hub |
| `Dockerfile` | the app's image |
| `nginx.conf` | nginx, mounted read-only |
| `postgres.env.example`, `../../.env.example` | the two settings files |
| `compose.import.yaml`, `import-mysql.sh` | the cutover only: the old data in ([docs/cutover.md](../../docs/cutover.md)) |
| `compose.restore-test.yaml` | a backup restored with no way out ([Restore test](#restore-test)) |

Run every command below on the server as root (or with `sudo`). For moving from the three old
stacks, follow [docs/cutover.md](../../docs/cutover.md); it uses the steps here.

## 1. Directories and owners

```bash
mkdir -p /srv/src /srv/stacks/hub \
         /srv/data/hub/postgres /srv/data/hub/media /srv/data/hub/curator /srv/data/hub/import

git clone https://github.com/DataSpotting/CC-Hub.git /srv/src/CC-Hub

# Each container writes as its own fixed uid, so each directory belongs to it.
chown 999:999         /srv/data/hub/postgres     # postgres
chown -R 10001:10001  /srv/data/hub/media /srv/data/hub/curator   # app

# Commands below run from here; the compose file is used through a link, so `git pull`
# updates it.
ln -sfn /srv/src/CC-Hub/deploy/docker/compose.yaml /srv/stacks/hub/compose.yaml
cd /srv/stacks/hub
```

## 2. Settings

```bash
cp /srv/src/CC-Hub/deploy/docker/postgres.env.example /srv/stacks/hub/postgres.env
cp /srv/src/CC-Hub/.env.example                       /srv/stacks/hub/hub.env
chmod 600 /srv/stacks/hub/*.env
```

`postgres.env`: choose `POSTGRES_PASSWORD`. `hub.env` is the hub's one settings file (posting, the
curator and metrics all read it); every setting is explained in it. On the server:

| Setting | Value |
|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://hub@postgres:5432/hub`, no password in it |
| `DATABASE_PASSWORD` | `POSTGRES_PASSWORD` from `postgres.env`, as it is |
| `ALLOWED_HOSTS` | `192.168.1.208:8001`: the address the browser shows, port included |
| `MEDIA_ROOT`, `CURATOR_DATA_DIR`, `APP_HOST`, `APP_PORT` | delete: compose fixes the paths, and the container always listens on 8080 |
| `OLLAMA_URL`, `READER_URL` | the PC: `http://192.168.1.77:11434`, `http://192.168.1.77:11435` |
| `R2_*` | [R2](#r2) |
| `DRY_RUN` | `false`. `true` does not hold posts back: a post that falls due is "sent" to nobody and marked posted. Use it only on a new install with nothing scheduled; check a cutover in the rehearsal instead |

**Both files are read literally** (`format: raw` in `compose.yaml`): write each value exactly as
it is, with no quotes, no backslashes and nothing after it. `$ @ % # ! & * ? / " :` and spaces
are just characters. The database password goes in `DATABASE_PASSWORD`, never inside
`DATABASE_URL`, where an `@` ends it and a `%` starts an escape. The exception to "no quotes" is
`ADMIN_PASSWORD_HASH`: an Argon2 hash never contains quotes, so the app strips any around it.

**Secrets for a new install.** Build the image (step 3), then generate them in a throwaway
container with no network:

```bash
docker run --rm -it --network none cc-hub:local python scripts/posting/gen_secrets.py
```

It asks for the hub's password and prints `CREDENTIAL_ENCRYPTION_KEY`, `SESSION_SECRET`,
`ADMIN_PASSWORD_HASH` and `METRICS_SECRET_KEY`; paste them into `hub.env` as they are. **Moving from
the old apps, do not generate new ones**: [docs/cutover.md](../../docs/cutover.md) says which old
values to carry over. A new `CREDENTIAL_ENCRYPTION_KEY` makes every stored platform token
unreadable, and a new `METRICS_SECRET_KEY` the YouTube grant.

Check what the containers will get (each `$` shows doubled, which is right):

```bash
docker compose config | grep -E 'ADMIN_PASSWORD_HASH|_PASSWORD'
```

## 3. First start

```bash
cd /srv/stacks/hub
docker compose build app
docker compose up -d --wait postgres
docker compose run --rm --no-deps app alembic upgrade head
# New install only (the cutover imports these instead): the curator's starting sources and topics.
docker compose run --rm --no-deps app python -m hub.curator seed
docker compose up -d --wait
```

Open `http://192.168.1.208:8001` and log in. `docker compose logs -f app` shows the app's log.

**Check from the server** (each should answer as shown):

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.208:8001/login     # 200
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: other' http://192.168.1.208:8001/login  # 403
docker compose exec -T app python -c "import urllib.request; print(urllib.request.urlopen('http://192.168.1.77:11434/api/tags', timeout=5).status)"  # 200 with the PC on
```

And from outside (a phone off Wi-Fi and off WireGuard), `http://<your public address>:8001` must
not answer.

## R2

Meta's servers download a Threads or Instagram post's photo from a public https address, and
nothing in the hub is public. So just before such a post, the hub puts the photo in a public R2
bucket under a name nobody can guess, and deletes it a minute after the post
(`hub/posting/services/r2.py`). Facebook, Bluesky and Mastodon take the file itself and never use
R2. Without R2, Threads takes text posts only and Instagram nothing.

In Cloudflare's dashboard (R2 is free up to 10 GB; these photos live for a minute):

1. **R2 → Create bucket**, e.g. `cypher-hub-photos`. Location: automatic.
2. The bucket → **Settings → Public access → R2.dev subdomain → Allow**. Copy the
   `https://pub-....r2.dev` address. (A custom domain on cypherreport.com works too and is
   Cloudflare's advice for production; either is fine for photos that live a minute.)
3. The bucket → **Settings → Object lifecycle rules → Add rule**: delete objects 1 day after
   upload, for the whole bucket. This is the backstop for a delete that never ran.
4. **R2 → Manage R2 API tokens → Create API token**: permission *Object Read & Write*, applied to
   **that bucket only**, no expiry or one you will renew. Copy the *Access Key ID* and *Secret
   Access Key* (shown once), and the account id from the R2 overview page.
5. In `hub.env`: `R2_ACCOUNT_ID`, `R2_BUCKET`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
   `R2_PUBLIC_URL` (the `https://pub-....r2.dev` address), then
   `docker compose up -d --force-recreate app`.

Settings → Threads / Instagram → Test connection no longer says photos need R2. R2 has only been
run against fakes: watch the first real Threads and Instagram photo posts.

## Day to day

**Updating:**

```bash
cd /srv/stacks/hub
# back up first (below)
git -C /srv/src/CC-Hub pull
docker compose build app
docker compose stop app
docker compose run --rm --no-deps app alembic upgrade head
docker compose up -d --wait
```

`stop app` comes first because the app has a fixed address on `web`: a `run` copy asks for the
same one, and while the app holds it Docker refuses with "Address already in use". Pending posts
are rebuilt from the database at start-up, and the 30-second stop period lets a post mid-send
finish first. The base images change only when their pinned tag and digest in `Dockerfile` or
`compose.yaml` are changed on purpose.

**Settings changed:** `docker compose up -d --force-recreate app` (`restart` does not re-read
`hub.env`).

**Weekly cleanup** of old uploads (cron; without `--apply` it only reports):

```cron
0 4 * * 0 cd /srv/stacks/hub && docker compose exec -T app python scripts/posting/cleanup.py --days 30 --apply
```

**Backups**, nightly. The dump is PostgreSQL's own custom format, consistent while the hub runs;
it reads the user and database from the postgres container's environment:

```cron
30 2 * * * cd /srv/stacks/hub && docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > /srv/backups/hub-$(date +\%F).dump
```

(`%` is escaped in a crontab.) Back up with it `/srv/data/hub/media`, `/srv/data/hub/curator`
(the curator's photos and the MBFC ratings file) and the two env files: the database names
photos in `media/`, and `CREDENTIAL_ENCRYPTION_KEY` and `METRICS_SECRET_KEY` are the only keys to
the stored platform tokens and the YouTube grant. Copy them off the server, as before.

## Restore test

Proves a backup restores, with no way for the restored hub to reach the internet: it holds live
platform tokens and posts due to go out. `compose.restore-test.yaml` puts the app and PostgreSQL
on internal networks only, forces `DRY_RUN`, and publishes nginx on `127.0.0.1:8081` alone. On
Windows, work in a WSL shell with Docker Desktop's WSL integration on, inside the WSL filesystem
(not `/mnt/c`: the `chown`s do not take there). The machine needs the internet once, to build
the image and pull the others.

```bash
git clone https://github.com/DataSpotting/CC-Hub.git ~/CC-Hub
export HUB_SRC=~/CC-Hub RESTORE_DIR=~/hub-restore
mkdir -p "$RESTORE_DIR"/postgres "$RESTORE_DIR"/media "$RESTORE_DIR"/curator
cp /path/to/backup/hub.env /path/to/backup/postgres.env "$RESTORE_DIR"/
cp /path/to/backup/hub-YYYY-MM-DD.dump "$RESTORE_DIR"/hub.dump
cp -a /path/to/backup/media/. "$RESTORE_DIR"/media/
cp -a /path/to/backup/curator/. "$RESTORE_DIR"/curator/
sudo chown 999:999 "$RESTORE_DIR"/postgres
sudo chown -R 10001:10001 "$RESTORE_DIR"/media "$RESTORE_DIR"/curator
chmod 644 "$RESTORE_DIR"/hub.dump

cd "$HUB_SRC"/deploy/docker
rt() { docker compose -f compose.restore-test.yaml "$@"; }
rt build app
rt up -d --wait postgres
rt exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --exit-on-error /restore/hub.dump'
rt run --rm --no-deps app alembic upgrade head     # nothing to do unless the backup is older than the code
rt up -d --wait
```

**Check the isolation first** (this must fail with a name-resolution error):

```bash
rt exec -T app python -c "import urllib.request; urllib.request.urlopen('https://example.com', timeout=5)"
```

Then open `http://localhost:8081`, log in with the hub's password, and look around: posts,
quotes, the curator's articles, the metrics pages. `rt down` when done; delete `$RESTORE_DIR`.

This was run end to end where it was written (a build, `pg_dump`, `pg_restore` into this stack,
login, the rows and embeddings back, the isolation check failing as it should).
