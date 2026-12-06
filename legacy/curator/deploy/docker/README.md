# The curator on the home server (Docker)

The curator runs on the home server (Ubuntu, Docker) at
<http://192.168.1.208:8001>, reachable from the home network and over WireGuard.
Ollama stays on the PC (`http://192.168.1.77:11434`). The posting app is on the
same server, reached inside Docker at `http://posting-app:8080` on the
`posting-api` network that its stack creates.

| On the server | What |
|---|---|
| `/srv/src/CC-NewsCurator` | this repository (the compose file is in `deploy/docker`), beside the posting app's `/srv/src/CC-SocialPosting` |
| `/srv/stacks/curator/curator.env` | the settings, secrets included |
| `/srv/data/curator` | `/data` in the container: `curator.db`, `media/`, `ratings/` |

The container runs as uid/gid 10001 on a read-only root file system and writes
only to `/data` and a `/tmp` held in memory. It is published only on
`192.168.1.208:8001`. It is on two networks. `egress` belongs to this stack alone
and is its way to the news sources and to Ollama on the PC. `posting-api` is the
posting stack's internal network, and the curator uses it only to reach the
posting app.

Every page needs the password, because other machines on the network (AI agents
on the PC among them) can reach it.

All commands below run on the server unless marked **PC**. The repository is
owned by root, hence `sudo git`; put `sudo` before `docker` too if your user is
not in the `docker` group.

Not sure which copy the running curator was built from? Docker remembers:

```bash
sudo docker ps --filter label=com.docker.compose.project=curator --format '{{.Names}}  {{.Label "com.docker.compose.project.working_dir"}}'
```

## 1. Ollama on the PC

Ollama has to listen on the network, not only on localhost, and the firewall
must let the server in, and nothing else.

**PC**, in PowerShell:

```powershell
setx OLLAMA_HOST 0.0.0.0:11434
```

Quit Ollama from the tray icon and start it again. Then, in PowerShell **as
administrator**:

```powershell
New-NetFirewallRule -DisplayName "Ollama from the home server" -Direction Inbound -Protocol TCP -LocalPort 11434 -RemoteAddress 192.168.1.208 -Action Allow
```

From the server, `curl http://192.168.1.77:11434/api/tags` should list your models.

## 2. The code, the data folder and the settings

```bash
sudo git clone https://github.com/DataSpotting/CC-NewsCurator.git /srv/src/CC-NewsCurator

sudo mkdir -p /srv/stacks/curator
sudo chown "$USER": /srv/stacks/curator

sudo install -d -o 10001 -g 10001 -m 750 /srv/data/curator

install -m 600 /dev/null /srv/stacks/curator/curator.env
nano /srv/stacks/curator/curator.env
```

Put this in `curator.env`. Then add any other lines from your Windows
`curator\.env` you changed, for example `NEWSAPI_KEY`, `GOOGLE_NEWS_LOCAL`,
`SUGGEST_THRESHOLD` and `POST_PLATFORMS`. Leave out `CURATOR_HOST`,
`CURATOR_PORT` and `CURATOR_DB_PATH`, which compose.yaml sets. No quotes around
values.

```ini
APP_TIMEZONE=America/Chicago

# The login: both lines come from step 3.
CURATOR_PASSWORD_HASH=
CURATOR_SESSION_SECRET=
# The address as the browser's address bar shows it, port included.
CURATOR_ALLOWED_HOSTS=192.168.1.208:8001

# Ollama on the PC, and the hours it is on for scoring.
OLLAMA_URL=http://192.168.1.77:11434
OLLAMA_MODEL=llama3.2
DRAFT_MODEL=
SCORE_WINDOW=07:00-12:00

# The posting app: its API inside Docker, and its address in a browser.
DROPLET_URL=http://posting-app:8080
DROPLET_PUBLIC_URL=https://post.cypherreport.com
CURATOR_API_TOKEN=<the same value as in the posting app's settings>
# The metrics dashboard, linked from the header with the posting app (blank hides it)
METRICS_URL=http://192.168.1.208:8002

# The PC's page reader, for articles a site will only show a browser
# (pagereader/README.md). Blank: summaries read pages from here only.
READER_URL=http://192.168.1.77:11435
READER_TOKEN=
```

## 3. Build, and make the password

```bash
cd /srv/src/CC-NewsCurator/deploy/docker
docker compose build
docker compose run --rm curator python -m curator hash-password
```

It asks for the password twice (12 characters or more) and prints the
`CURATOR_PASSWORD_HASH=` and `CURATOR_SESSION_SECRET=` lines. Paste them into
`curator.env` in place of the empty ones. To change the password later, run the
same command and replace both lines. Either new line logs every browser out.

## 4. Move the data from the PC

**PC**: stop the curator first. Close `serve`, and switch off any Task Scheduler
task that runs `serve` or `all`, because two curators must not run at once. Then,
from the repository folder:

```powershell
.venv-curator\Scripts\python -c "import sqlite3; s=sqlite3.connect(r'curator\data\curator.db'); d=sqlite3.connect(r'curator\data\curator-move.db'); s.backup(d); d.close(); s.close()"
scp curator\data\curator-move.db <you>@192.168.1.208:/tmp/curator.db
scp -r curator\data\media <you>@192.168.1.208:/tmp/curator-media
scp -r curator\data\ratings <you>@192.168.1.208:/tmp/curator-ratings
```

(Skip a `scp -r` line if that folder does not exist.) Then on the server:

```bash
sudo install -o 10001 -g 10001 -m 640 /tmp/curator.db /srv/data/curator/curator.db
sudo cp -r /tmp/curator-media /srv/data/curator/media
sudo cp -r /tmp/curator-ratings /srv/data/curator/ratings
sudo chown -R 10001:10001 /srv/data/curator
rm -rf /tmp/curator.db /tmp/curator-media /tmp/curator-ratings
```

Starting fresh instead? Skip this step, and after step 5 run
`docker compose exec curator python -m curator seed`.

## 5. Start it

```bash
cd /srv/src/CC-NewsCurator/deploy/docker
docker compose up -d
docker compose ps                 # "healthy" after a minute
docker compose logs -f curator    # Ctrl+C to stop following
```

Open <http://192.168.1.208:8001> and log in.

## 6. The posting app

Memes and quote cards are made on the posting app's Compose page, which opens as a
popup and hands the picture back. It only hands a picture back to an origin its
own settings name, so in the posting app's settings set:

```ini
CURATOR_ORIGIN=http://192.168.1.208:8001
```

Then restart the posting app. The curator opens that popup at
`DROPLET_PUBLIC_URL`, and only accepts a picture sent from there.

## 7. The page reader on the PC (optional)

Some sites (The Atlantic, for one) refuse the server even for a gift link but show
the article to a real browser. The page reader runs Chrome on the PC for summaries
of those; `pagereader/README.md` sets it up, and `READER_URL` / `READER_TOKEN` above
point the curator at it. Without it, summaries read pages from the server only.

## Updating

```bash
sudo git -C /srv/src/CC-NewsCurator pull
cd /srv/src/CC-NewsCurator/deploy/docker
docker compose up -d --build
docker compose ps                 # "healthy" after a minute
```

The database is upgraded in place on start-up, as on Windows, so there is no
migration step (unlike the posting app's `alembic upgrade head`). The service is
called `curator`, not `app`. "Already up to date" from the pull does not mean the
running container is: it is only rebuilt by `--build`.

## Backups

The nightly backup copies a consistent snapshot while the curator runs, with
SQLite's own backup, then copies `/srv/data/curator/backup-copy.db` off the
server:

```bash
cd /srv/src/CC-NewsCurator/deploy/docker
docker compose exec -T curator python -c "import sqlite3; s=sqlite3.connect('/data/curator.db'); d=sqlite3.connect('/data/backup-copy.db'); s.backup(d); d.close(); s.close()"
```

From any other folder, add
`-f /srv/src/CC-NewsCurator/deploy/docker/compose.yaml` after `docker compose`.
Back up `/srv/data/curator/media` and `/srv/data/curator/ratings` as they are.

## Other commands

Any `python -m curator` command runs inside the container:

```bash
docker compose exec curator python -m curator score --status
docker compose exec curator python -m curator prune --dry-run
```

To import outlet ratings, put the downloaded file in `/srv/data/curator/ratings/`
(owned by 10001) and name it by its file name alone:

```bash
docker compose exec curator python -m curator ratings mbfc --from-file mbfc_all.json --dry-run
```

## When the PC is off

Outside `SCORE_WINDOW` the curator asks Ollama nothing for scoring: it collects,
fetches trends, sends posts and prunes as usual. Trends that appear on several
boards are matched by shared words instead of embeddings. Drafting runs whenever
Ollama answers.

Inside the window it checks every 30 minutes and scores whatever is waiting,
provided Ollama answers. The Articles page shows when scoring last finished and
when it next runs. **Catch up** scores now if nothing has finished today, for a day
the PC was off all morning.
