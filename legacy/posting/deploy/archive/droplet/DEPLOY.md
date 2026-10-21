# Deploying to the droplet (archived)

> **Archived.** The app no longer runs on the droplet: it runs in Docker on the
> operator's home server, behind a Cloudflare Tunnel -- see
> [deploy/docker/README.md](../../docker/README.md) and
> [deploy/DEPLOY.md](../../DEPLOY.md). This file is kept for the record and for a
> rebuild on a plain VM. `deploy/nginx.conf` and `deploy/social-posting.service`
> below are now in this folder.

Target: the existing $7 DigitalOcean droplet, behind Nginx and TLS on a real
domain, with MySQL already installed.

Work through this in order. Steps 1–6 get the app running behind a login;
step 7 onwards connects the platforms.

---

## 1. Point a domain at the droplet

Create an `A` record for the hostname you want (say `posting.example.com`)
pointing at the droplet's IPv4 address. Confirm before continuing, since
certbot will fail otherwise:

```bash
dig +short posting.example.com
```

## 2. System packages

```bash
sudo apt update
sudo apt install -y python3-venv python3-dev build-essential \
                    nginx certbot python3-certbot-nginx \
                    libjpeg-dev zlib1g-dev fonts-dejavu-core
```

`fonts-dejavu-core` matters: without a TrueType font the quote cards fall back
to a bitmap font that cannot scale, and the autofit stops working.

## 3. Database

```bash
sudo mysql
```

```sql
CREATE DATABASE social_media_posting
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'smp'@'localhost' IDENTIFIED BY 'a-long-random-password';
GRANT ALL PRIVILEGES ON social_media_posting.* TO 'smp'@'localhost';
FLUSH PRIVILEGES;
```

The app stores every datetime in UTC and converts for display, so the server's
timezone does not matter. If you would rather it were explicit:

```sql
SET GLOBAL time_zone = '+00:00';
```

## 4. Application

```bash
sudo mkdir -p /home/social-media-posting /var/log/social-posting
sudo chown -R www-data:www-data /home/social-media-posting /var/log/social-posting

sudo -u www-data git clone https://github.com/DataSpotting/CC-SocialPosting.git \
    /home/social-media-posting
cd /home/social-media-posting

sudo -u www-data python3 -m venv venv
sudo -u www-data venv/bin/pip install --upgrade pip
sudo -u www-data venv/bin/pip install -r requirements.txt
```

## 5. Configuration

Generate the secrets:

```bash
sudo -u www-data venv/bin/python scripts/gen_secrets.py
```

It prints three lines and prompts for the dashboard password. Write the `.env`:

```bash
sudo -u www-data tee /home/social-media-posting/.env > /dev/null <<'EOF'
DATABASE_URL=mysql+asyncmy://smp:a-long-random-password@127.0.0.1:3306/social_media_posting

APP_HOST=127.0.0.1
APP_PORT=8080
APP_TIMEZONE=America/New_York
PUBLIC_BASE_URL=https://posting.example.com
LOG_LEVEL=INFO

# Leave this on until you have watched a few posts go through in the log.
DRY_RUN=true

CREDENTIAL_ENCRYPTION_KEY=<from gen_secrets.py>
SESSION_SECRET=<from gen_secrets.py>
ADMIN_PASSWORD_HASH=<from gen_secrets.py>
SESSION_MAX_AGE_SECONDS=604800

MEDIA_ROOT=/home/social-media-posting/media
MAX_UPLOAD_MB=25
# Optional: GIF search on Compose (free key from developers.giphy.com). Blank = search off; GIF uploads still work.
GIPHY_API_KEY=

MISFIRE_GRACE_HOURS=2
SCHEDULER_HORIZON_HOURS=26
SCHEDULER_REFILL_HOUR=3
EOF

sudo chmod 600 /home/social-media-posting/.env
sudo chown www-data:www-data /home/social-media-posting/.env
```

`CREDENTIAL_ENCRYPTION_KEY` decrypts every stored platform token. Back it up
somewhere outside the droplet. Changing it does not break the app, but every
saved credential becomes unreadable and has to be re-entered in Settings.

Create the schema:

```bash
cd /home/social-media-posting
sudo -u www-data venv/bin/python scripts/init_db.py
sudo -u www-data venv/bin/alembic stamp head
```

`alembic stamp head` records that the schema is current, so later upgrades run
only the migrations added after this point.

Optionally load demo quotes:

```bash
sudo -u www-data venv/bin/python scripts/seed_demo.py
```

## 6. Service, Nginx and TLS

```bash
sudo cp deploy/social-posting.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now social-posting
sudo systemctl status social-posting
curl -s localhost:8080/health    # {"status":"ok","dry_run":true}
```

Then Nginx:

```bash
sudo cp deploy/nginx.conf /etc/nginx/sites-available/social-posting
sudo sed -i 's/posting.example.com/YOUR-DOMAIN/g' \
    /etc/nginx/sites-available/social-posting
sudo ln -sf /etc/nginx/sites-available/social-posting /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl reload nginx
```

The config references certificate files that do not exist yet, so `nginx -t`
will fail on the TLS block until certbot has run. Either comment out the
`listen 443` block for the first `nginx -t`, or just run certbot now and let it
sort the config out:

```bash
sudo certbot --nginx -d YOUR-DOMAIN
sudo nginx -t && sudo systemctl reload nginx
```

Certbot installs its own renewal timer; confirm with
`sudo systemctl list-timers | grep certbot`.

Open `https://YOUR-DOMAIN`, log in, and check that the Dashboard shows the
scheduler as running.

Lock the firewall down to the two ports that need to be open:

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

## 7. Platform credentials

### Bluesky

1. bsky.app → Settings → Privacy and Security → App Passwords → Add.
2. In the dashboard, Settings → Bluesky: handle (e.g. `you.bsky.social`) and
   the app password.
3. Click **Test connection** — it reaches the live API and ignores dry-run
   mode, so it is a real check.

Use an app password, never the account password.

### Mastodon

The quickest of the three — no app review, no OAuth round trip.

1. On your instance: Preferences → Development → New application.
2. Name it anything; tick **write:statuses** and **write:media**. Nothing else
   is needed, and a narrower token is a smaller thing to lose.
3. Save, reopen the application, and copy **Your access token** (the third of
   the three strings, not the client key or secret).
4. Settings → Mastodon: the instance URL (`https://mastodon.social`) and the
   token.
5. Test connection — it reports the handle and the instance's real character
   limit.

Most instances allow 500 characters, but it is per-instance; if yours allows
more, put the number in the optional **Character limit** field or posts will
be rejected here before they are ever sent. Pleroma, Akkoma and GoToSocial
speak the same API and work with the same adapter.

### Facebook Page and Threads (Meta)

Both come from one Meta developer app. You post as yourself, so the app
**stays in Development mode and needs no App Review and no business
verification** -- that is only for apps other people log in to.

**Once: the app.**

1. Go to developers.facebook.com, log in with the Facebook account that
   administers your Page, and accept the developer terms.
2. **My Apps -> Create App.** Name it anything. When asked for use cases,
   choose the one for managing a **Page** (posting to and reading your Page).
   Then add the **Threads API** use case too. If the dashboard will not put
   both in one app, make a second app for Threads -- nothing here assumes they
   share one.
3. Leave the app in Development mode. Note the **App ID** and **App secret**
   (App settings -> Basic).

**Facebook Page.**

1. Open **Graph API Explorer** (Tools -> Graph API Explorer). Pick your app,
   then *Generate Access Token* with these permissions ticked:
   `pages_manage_posts`, `pages_read_engagement`, `pages_show_list`, and
   `pages_manage_engagement` -- that last one lets the news curator's posts put
   their link in the first comment. Without it those posts go out with no link
   (*Test connection* warns you).
2. That token dies in about an hour, and a Page token copied from it dies
   with it. Swap it for one that does not expire:

   ```bash
   .venv/bin/python scripts/meta_token.py --app-id YOUR_APP_ID
   ```

   It prompts for the app secret and the token, so neither is left in your
   shell history, and prints each Page's ID and a token marked
   `Expires: never`. It stores nothing.
3. **Settings -> Facebook Page**: paste the Page ID and Page token ->
   *Test connection*. Leave *App secret* blank unless you switched on
   "Require App Secret" under App settings -> Advanced.

Facebook uploads images directly, so card posts work from your own machine
as well as the droplet.

**Threads.**

1. In the app: **App roles -> Roles -> Add People -> Threads Tester**, and
   enter your Threads username.
2. Accept the invite in Threads: **Settings -> Account -> Website
   permissions -> Invites**. Until you do, every call fails with a
   permissions error.
3. In the Threads use case, generate a user token with `threads_basic`,
   `threads_content_publish` and `threads_manage_replies` (the last lets news
   posts put their link in the first reply; as the app's own tester you need no
   App Review for it). It lasts an hour; swap it for a 60-day one:

   ```bash
   .venv/bin/python scripts/meta_token.py --threads
   ```

   The Threads use case has its own app secret, shown in its settings.
4. **Settings -> Threads**: paste the token (leave the user ID blank) ->
   *Test connection*.

After that the token looks after itself: the daily job renews it every week,
and Settings shows when it was last renewed and when it expires. If a renewal
fails, Settings says why and the dashboard warns you with two weeks to spare.

Threads fetches images from a URL rather than taking the bytes, so **card
posts to Threads only work on the droplet** with HTTPS and `PUBLIC_BASE_URL`
set to its address. Run locally, image posts to Threads are refused with that
explanation; text posts work anywhere.

**Limits.** Threads: 500 characters, where an emoji counts as several;
250 posts a day. Facebook: generous enough not to matter here.

### Reddit

1. reddit.com/prefs/apps → create another app → type **script**.
2. Redirect URI can be `http://localhost:8080` — script apps do not use it.
3. Client ID is the string under the app name; the secret is labelled
   "secret".
4. Settings → Reddit: client ID, secret, username (no `u/`), password.
5. Test connection.

Reddit rate limits new or low-karma accounts to roughly one post every ten
minutes, and many subreddits require flair or a minimum karma. Try `r/test`
first.

If the account has 2FA, script auth needs `password:123456` with a current
code, which expires — a dedicated posting account without 2FA is far easier to
automate.

## 8. Going live

Watch a few dry runs first:

```bash
sudo tail -f /var/log/social-posting/error.log
```

The app's own messages -- posts, dry runs, readings, warnings -- are in
`error.log` despite the name: Python's logging writes to stderr, and the service
sends stderr there. `app.log` holds only uvicorn's request lines. `journalctl -u
social-posting` shows starts and stops, not these messages.

Compose a post scheduled a couple of minutes out and confirm the log shows
`[DRY RUN] would post to ...` at the right second. When you are satisfied:

```bash
sudo sed -i 's/^DRY_RUN=true/DRY_RUN=false/' /home/social-media-posting/.env
sudo systemctl restart social-posting
```

The dry-run banner disappears from the dashboard. Send one real post to each
platform and check it landed before setting up recurring schedules.

## 8a. The news curator (optional)

The curator (DataSpotting/CC-news-curator) runs on your PC and hands approved
stories to this app. To let it in:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
sudo -u www-data nano /home/social-media-posting/.env    # CURATOR_API_TOKEN=<that value>
sudo -u www-data venv/bin/alembic upgrade head           # adds scheduled_posts.external_ref
sudo systemctl restart social-posting
```

Put the same token and `DROPLET_URL=https://your.domain` in the curator's
`curator/.env`. Nothing else is exposed: `/api/curator/*` answers only to that
token, and with no token set it answers 503. Nginx needs no change -- it already
proxies `/api/`.

## 9. Housekeeping

Prune old quote cards, finished posts' uploaded photos and image-post copies
weekly. It reads the database to know which posts still need their files, so it
runs as `www-data` (a dry run without `--apply` shows what would go):

```bash
sudo crontab -u www-data -e
```

```cron
0 4 * * 0 /home/social-media-posting/venv/bin/python /home/social-media-posting/scripts/cleanup.py --days 30 --apply
```

Back up the database:

```cron
30 3 * * * mysqldump --single-transaction social_media_posting | gzip > /home/social-media-posting/backups/db-$(date +\%F).sql.gz
```

Create `backups/` first and prune it; a 1 GB droplet fills faster than you
expect.

---

## Updating

```bash
cd /home/social-media-posting
# Back up first. As root, with full paths, so the file has somewhere to go.
sudo mkdir -p /home/social-media-posting/backups
sudo sh -c 'mysqldump --single-transaction social_media_posting | gzip > /home/social-media-posting/backups/db-$(date +%F).sql.gz'

sudo -u deployer git pull origin main
sudo -u deployer venv/bin/pip install -r requirements.txt
sudo -u www-data venv/bin/alembic upgrade head
sudo systemctl restart social-posting
curl -s https://YOUR-DOMAIN/health
```

Each step runs as the user it needs. The checkout and the venv belong to
`deployer`, and git refuses to work in a folder owned by someone else ("dubious
ownership"). `.env` is readable by `www-data` only, as it holds the secrets, so
alembic, which reads the database URL from it, runs as `www-data`, the same
user as the service. git pulls over SSH with a read-only deploy key,
`/home/deployer/.ssh/github_cc_socialposting`, set as the checkout's
`core.sshCommand`.

Pending posts are rebuilt from the database on startup, so a restart does not
lose scheduled work. A post whose slot passes while the service is down still
goes out if it is within `MISFIRE_GRACE_HOURS`; beyond that it is marked
skipped rather than posted late.

## Troubleshooting

**Service will not start.** `sudo journalctl -u social-posting -n 50`. A
missing secret is reported by name at startup.

**Posts stay pending.** Check the Dashboard's scheduler line. `next wake`
should be the earliest scheduled post. There is no polling loop, so silence in
the log between posts is normal and not a sign of a problem.

**Everything posts as a dry run.** Either `DRY_RUN=true` is still set, or that
platform has no stored credentials — the delivery log says which, in the
`reason` field.

**`Can't connect to MySQL`.** Confirm `DATABASE_URL` uses `127.0.0.1` rather
than `localhost`; the latter makes the driver try a unix socket.

**Quote posts are skipped.** The pool is exhausted — every active quote was
posted inside the cooldown. Add quotes, shorten the cooldown on the series, or
reset a quote's cooldown from the Quotes page.
