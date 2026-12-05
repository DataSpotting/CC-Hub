# CC-SocialPosting in Docker

The app on the home server (Ubuntu, Docker Engine with the Compose plugin),
reached from outside only through a Cloudflare Tunnel. Four containers, no port
open on the host:

```
internet ── Cloudflare ══ tunnel ══ cloudflared ──tunnel── nginx ──web── app ──db── mysql
                                       │                                 │
                               cloudflared-egress                        ├── egress       (the platforms' APIs)
                                                                         └── posting-api  (the curator)
```

| Service       | Image (pinned by tag and digest)        | Runs as     | Writes to |
|---------------|-----------------------------------------|-------------|-----------|
| `mysql`       | `mysql:8.4.11`                          | 999:999     | `/srv/data/posting/mysql` |
| `app`         | built from this repository (`Dockerfile`) | 10001:10001 | `/srv/data/posting/media` |
| `nginx`       | `nginxinc/nginx-unprivileged:1.30.6-alpine` | 101:101 | nothing (reads `media/generated`) |
| `cloudflared` | `cloudflare/cloudflared:2026.10.2`      | 65532:65532 | nothing (reads its config) |

Every one runs with a read-only root filesystem, `cap_drop: ALL`, no
capabilities added back (none was needed) and `no-new-privileges`; the only
writable places are the volumes above and small tmpfs mounts (`/tmp`, MySQL's
socket directory). `db`, `web`, `tunnel` and `posting-api` are internal
networks: no route out. The app trusts `X-Forwarded-For` only from nginx's
fixed address (`172.31.241.10`), and nginx trusts `CF-Connecting-IP` only from
the tunnel network, so the login limits see each visitor's own address.

Files here:

| File | What it is |
|------|------------|
| `Dockerfile` | the app image; `Dockerfile.dockerignore` is its build-context filter |
| `compose.yaml` | production, with the host paths below |
| `nginx.conf` | mounted into nginx by both compose files |
| `app.env.example`, `mysql.env.example` | templates for `/srv/stacks/posting/*.env` |
| `compose.restore-test.yaml` | a restored backup on another machine, offline ([Restore test](#restore-test)) |

All commands below run on the server as root (or with `sudo`).

## 1. Directories and owners

```bash
mkdir -p /srv/src /srv/stacks/posting \
         /srv/data/posting/mysql \
         /srv/data/posting/media/generated \
         /srv/data/posting/cloudflared

git clone https://github.com/DataSpotting/CC-SocialPosting.git /srv/src/CC-SocialPosting

# Each container writes as its own fixed uid, so each directory belongs to it.
chown 999:999           /srv/data/posting/mysql        # mysql
chown -R 10001:10001    /srv/data/posting/media        # app
chown -R 65532:65532    /srv/data/posting/cloudflared  # cloudflared
# nginx (uid 101) only reads media/generated, through the world-readable
# permissions the app gives the cards it writes; nothing to chown for it.

# Commands below are run from here; the compose file is used through a link,
# so `git pull` updates it.
ln -sfn /srv/src/CC-SocialPosting/deploy/docker/compose.yaml /srv/stacks/posting/compose.yaml
cd /srv/stacks/posting
```

`media/generated` has to exist before the first start: nginx mounts that one
folder, and Docker would create a missing one owned by root.

## 2. Settings

```bash
cp /srv/src/CC-SocialPosting/deploy/docker/mysql.env.example /srv/stacks/posting/mysql.env
cp /srv/src/CC-SocialPosting/deploy/docker/app.env.example   /srv/stacks/posting/app.env
chmod 600 /srv/stacks/posting/*.env
```

Edit both. `mysql.env` sets the root password and the app's database user;
`app.env` takes the same user's password in `DATABASE_PASSWORD`, with `mysql` as
the host in `DATABASE_URL`.

**Passwords with special characters.** Both files are read *literally*
(`format: raw` in `compose.yaml`), so write every value exactly as it is: no
quotes, no backslashes, nothing after it. `$ @ % # ! & * ? / " :` and spaces are
all just characters. Three rules are left:

- **No quotes and no trailing spaces**, because they would become part of the
  value. The exception is `ADMIN_PASSWORD_HASH`: an Argon2 hash never contains
  quotes, so the app strips any around it. A hash put in single quotes (as an
  earlier version of this README said to) still works, and so does the
  unquoted hash from the old `.env`.
- **The database password goes in `DATABASE_PASSWORD`, not inside
  `DATABASE_URL`.** Inside the URL an `@` ends the password and a `%` starts an
  escape. The app puts `DATABASE_PASSWORD` into the URL with the escaping done
  for you; leave the password out of the URL
  (`mysql+asyncmy://smp@mysql:3306/social_media_posting`).
- **The two MySQL passwords cannot contain `'` or `\`.** MySQL's own setup
  script pastes them into SQL unescaped. The mysql container refuses to start
  with either, with a message saying so, instead of half-finishing its setup.

Older Docker Compose releases do not know `format: raw` and refuse the file
outright; if `docker compose config` complains about `format`, update Docker.

**Coming from the current server's `.env`**, copy its values across with these
changes:

| Setting | Change |
|---------|--------|
| `DATABASE_URL` | `mysql+asyncmy://smp@mysql:3306/social_media_posting`, no password in it |
| `DATABASE_PASSWORD` | new: `MYSQL_PASSWORD` from `mysql.env`, as it is |
| `ADMIN_PASSWORD_HASH` | unchanged, copied as it is (quotes optional, see above) |
| `MEDIA_ROOT`, `APP_HOST`, `APP_PORT` | delete (compose fixes `MEDIA_ROOT=/data/media`; the container always listens on 8080) |
| `PUBLIC_BASE_URL` | the public `https://` hostname the tunnel serves |
| everything else | unchanged -- above all the same `CREDENTIAL_ENCRYPTION_KEY`, or every stored platform token becomes unreadable |

Check what the containers will get:

```bash
docker compose config | grep -E 'ADMIN_PASSWORD_HASH|_PASSWORD'
# The hash shows as $$argon2id$$v=19$$m=...: config prints each $ doubled, which is right.
```

If the app's log says `ADMIN_PASSWORD_HASH does not look like an Argon2 hash`, the
hash is damaged (usually its `$` parts were expanded away). Copy it again from the
old `.env`, or make a new one (below).

**Secrets for a new install.** Build the image, then generate them in a
throwaway container with no network:

```bash
docker compose build app
docker run --rm -it --network none cc-socialposting:local python scripts/gen_secrets.py
```

Paste the three lines into `app.env` as they are.

## 3. The tunnel

`/srv/data/posting/cloudflared/` holds `config.yml` and the tunnel's
credentials file, both read-only to the container. Reuse the tunnel you have:
copy its `<tunnel-UUID>.json` here and write

```yaml
# /srv/data/posting/cloudflared/config.yml
tunnel: <tunnel-UUID>
credentials-file: /etc/cloudflared/<tunnel-UUID>.json
ingress:
  - hostname: posting.example.com
    service: http://nginx:8081
  - service: http_status:404
```

(A new tunnel: `cloudflared tunnel login`, `cloudflared tunnel create posting`
and `cloudflared tunnel route dns posting posting.example.com` on any machine
with cloudflared, then copy the JSON it writes.) If the tunnel's routes are
managed in the Cloudflare dashboard instead, point the hostname's service at
`http://nginx:8081` there.

```bash
chown -R 65532:65532 /srv/data/posting/cloudflared
chmod 600 /srv/data/posting/cloudflared/*
```

## 4. First start

```bash
cd /srv/stacks/posting
docker compose build app
docker compose up -d mysql
docker compose ps mysql            # wait for "(healthy)"; the first start takes a minute
```

Then **either** a fresh database:

```bash
docker compose run --rm app python scripts/init_db.py      # creates the tables and stamps Alembic at head
# Optional: docker compose run --rm app python scripts/seed_demo.py
```

**or** move the current server's data across. Take a dump of the app's
database on the old server (that database only, not `--all-databases`) and copy
its media folder, then:

```bash
gunzip -c /path/to/db.sql.gz | docker compose exec -T mysql \
  sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot social_media_posting'

rsync -a old-server:/path/to/media/ /srv/data/posting/media/
chown -R 10001:10001 /srv/data/posting/media
chmod -R u=rwX,go=rX /srv/data/posting/media/generated     # nginx reads these

docker compose run --rm app alembic upgrade head            # brings an older schema up to date
```

Stop the old server's app before taking the dump, or both will post.
Then:

```bash
docker compose up -d
docker compose ps                  # all four "(healthy)"
docker compose exec -T app python -c \
  "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
# {"status":"ok","dry_run":true}
```

Open the public address, log in, and check that the Dashboard shows the
scheduler running. Going live (`DRY_RUN=false`) and the platform setup are in
[deploy/DEPLOY.md](../DEPLOY.md).

## Day to day

```bash
cd /srv/stacks/posting
docker compose logs -f app                     # the app's messages: posts, dry runs, readings, warnings
docker compose logs --since 1h nginx           # requests, with each visitor's real address
docker compose ps
```

**A changed `app.env` needs `docker compose up -d app`**, not `restart`:
`restart` keeps the environment the container was created with.

**Housekeeping**, weekly from root's crontab (`crontab -e`):

```cron
0 4 * * 0 cd /srv/stacks/posting && docker compose exec -T app python scripts/cleanup.py --days 30 --apply
```

Without `--apply` it only reports what it would delete.

**Backups.** The nightly dump reads the root password from the mysql
container's own environment:

```bash
docker compose exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -uroot --single-transaction social_media_posting' | gzip > db-$(date +%F).sql.gz
```

Back up `/srv/data/posting/media` and the two env files with it: the database
names photos in `media/`, and `CREDENTIAL_ENCRYPTION_KEY` is the only key to
the stored platform tokens.

**Updating:**

```bash
cd /srv/stacks/posting
# back up first (above)
git -C /srv/src/CC-SocialPosting pull
docker compose build app
docker compose stop app
docker compose run --rm app alembic upgrade head
docker compose up -d
```

`stop app` comes first because the app has a fixed address on `web`: a
`run` copy asks for the same one, and while the app holds it Docker refuses
with "Address already in use". `up -d` then recreates the app; pending posts are rebuilt from the database at
startup, and the 30-second stop period lets a post mid-send finish first. The
base images change only when their pinned tag and digest in `Dockerfile` or
`compose.yaml` are changed on purpose.

**The curator** joins the `posting-api` network from its own compose file and
calls the app there, without going through Cloudflare:

```yaml
# in the curator's compose.yaml
services:
  curator:
    networks: [default, posting-api]
    environment:
      DROPLET_URL: http://posting-app:8080      # /api/curator/* and /health
networks:
  posting-api:
    external: true
```

This stack creates `posting-api`, so start it first. `docker compose down`
here cannot remove that network while the curator is attached to it; use
`up -d` / `stop`, or stop the curator first.

## Restore test

Proves a backup restores, on Windows with WSL 2 and Docker Desktop (or any
Docker host), with no way for the restored app to reach the internet: it holds
live platform tokens and posts due to go out. `compose.restore-test.yaml` puts
the app and MySQL on internal networks only and publishes nginx on
`127.0.0.1:8081` alone; there is no cloudflared.

Work in a WSL shell (Ubuntu), with Docker Desktop's WSL integration on, and keep
everything in the WSL filesystem, not under `/mnt/c`: MySQL on a Windows drive is
slow and the `chown`s below do not take there. The machine itself needs the
internet once, to build the image and pull the others; after that nothing in the
stack can reach it. (For a machine that is offline throughout, `docker save` the
four images elsewhere and `docker load` them there.)

**1. Lay out the backup.**

```bash
git clone https://github.com/DataSpotting/CC-SocialPosting.git ~/CC-SocialPosting
export POSTING_SRC=~/CC-SocialPosting
export RESTORE_DIR=~/posting-restore
mkdir -p "$RESTORE_DIR"/mysql "$RESTORE_DIR"/media
cp /path/to/backup/app.env /path/to/backup/mysql.env "$RESTORE_DIR"/
cp /path/to/backup/db-YYYY-MM-DD.sql.gz "$RESTORE_DIR"/db.sql.gz
cp -a /path/to/backup/media/. "$RESTORE_DIR"/media/
mkdir -p "$RESTORE_DIR"/media/generated
sudo chown 999:999 "$RESTORE_DIR"/mysql
sudo chown -R 10001:10001 "$RESTORE_DIR"/media

cd "$POSTING_SRC"/deploy/docker
alias rt='docker compose -f compose.restore-test.yaml'
rt build app
```

`mysql/` must start empty: MySQL creates the database and the app's user from
`mysql.env` on that first start, and the dump fills it.

`app.env` here can be the old server's `.env`, copied as it is: values are read
literally, so the unquoted `ADMIN_PASSWORD_HASH` keeps its `$` parts (quotes
around it are fine too). Its `DATABASE_URL` must point at `mysql:3306` with the
password of `mysql.env`'s `MYSQL_PASSWORD`, best given as `DATABASE_PASSWORD`
(README, [Settings](#2-settings)). Check before going on:

```bash
rt config | grep -E 'ADMIN_PASSWORD_HASH|_PASSWORD'    # the hash starts $$argon2id$$
```

**2. Check the isolation -- before the app is started.** A throwaway container
on the app's own networks tries to reach the internet:

```bash
rt run --rm --no-deps app python -c "
import socket
for host in ('1.1.1.1', 'example.com'):
    try:
        socket.create_connection((host, 443), timeout=5).close()
    except OSError as exc:
        print('blocked:', host, '-', exc)
    else:
        raise SystemExit(f'REACHED {host}: this network is NOT isolated -- stop here')
print('Isolated.')
"
```

Expect `Network is unreachable` and a name-resolution failure, then
`Isolated.` Anything that says `REACHED` means stop: do not start the app.

**3. Start MySQL and import.**

```bash
rt up -d --wait mysql
gunzip -c "$RESTORE_DIR"/db.sql.gz | rt exec -T mysql \
  sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot social_media_posting'
```

**4. Count what came back** -- and run the same query on production to compare:

```bash
rt exec -T mysql sh -c 'exec env MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -uroot -t social_media_posting' <<'SQL'
SELECT 'scheduled_posts' AS table_name, COUNT(*) AS row_count FROM scheduled_posts
UNION ALL SELECT 'published_posts',      COUNT(*) FROM published_posts
UNION ALL SELECT 'engagement_snapshots', COUNT(*) FROM engagement_snapshots
UNION ALL SELECT 'quotes',               COUNT(*) FROM quotes
UNION ALL SELECT 'authors',              COUNT(*) FROM authors
UNION ALL SELECT 'library_photos',       COUNT(*) FROM library_photos;
SQL
```

**5. Start the app.**

```bash
rt run --rm app alembic upgrade head      # nothing to do unless the backup predates this code
rt up -d --wait
```

Open <http://localhost:8081> and log in with the production password.

`PUBLIC_BASE_URL` must be `http://localhost:8081` here, and the compose file
sets it so whatever `app.env` says: with production's `https://` address the
login cookie is marked Secure, a browser never sends it back over plain http,
and every page after the login asks for the password again. The compose file
also forces `DRY_RUN=true`, a second guard behind the missing route out.

The scheduler runs on the copy as it would on the server: posts due within
`MISFIRE_GRACE_HOURS` "send" as dry runs, older ones are marked skipped, and token
renewals fail for want of a network. That changes only this copy.

**6. Clean up.**

```bash
rt down
sudo rm -rf "$RESTORE_DIR"
```

**The metrics app** (CC-CypherMetrics) joins `posting-api` the same way and
pulls from `/api/export/*` with `METRICS_API_TOKEN` (set in `app.env`, a
different value from `CURATOR_API_TOKEN`). It only reads: posts, engagement
readings and follower counts. This app never calls it. To rotate the token, edit
`app.env` here and the metrics app's env file, then recreate both containers
(`docker compose up -d --force-recreate`; `restart` does not re-read env files).

The `db` network is named `posting-db` (no project prefix) so the metrics stack can
join it as `external`; it is still internal. **Renaming it on a running stack needs
`docker compose up -d --force-recreate mysql app`**: a plain `up -d` creates the new
network and removes the old one, but leaves `mysql` and `app` pointing at the old name,
so they fail to start ("network posting_db not found"). The data is in the host
directories and is not touched. A fresh install is unaffected. To give the metrics app
its database, see CC-CypherMetrics `deploy/docker/README.md`.
