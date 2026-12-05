# Deploying

The app runs in Docker on the operator's home server, reached only through a
Cloudflare Tunnel: MySQL, the app, nginx and cloudflared, each in its own
read-only container with no port open on the host. Earlier notes (CLAUDE.md,
the curator's `DROPLET_URL`) still call it "the droplet"; that now means this
server.

The droplet's instructions -- apt, certbot, ufw, systemd, a venv -- are kept in
[deploy/archive/droplet/](archive/droplet/DEPLOY.md) for the record.

Work through this in order. Step 1 gets the app running behind a login; step 2
onwards connects the platforms. Commands run on the server as root, from
`/srv/stacks/posting`.

---

## 1. Install

[deploy/docker/README.md](docker/README.md): directories and owners, `app.env`
and `mysql.env`, the tunnel's `config.yml`, first start (a fresh database or the
current server's data), Alembic, and the restore test.

## 2. Platform credentials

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
   cd /srv/stacks/posting
   docker compose run --rm --no-deps app python scripts/meta_token.py --app-id YOUR_APP_ID
   ```

   (Or `.venv/bin/python scripts/meta_token.py ...` from any checkout with a venv.)

   It prompts for the app secret and the token, so neither is left in your
   shell history, and prints each Page's ID and a token marked
   `Expires: never`. It stores nothing.
3. **Settings -> Facebook Page**: paste the Page ID and Page token ->
   *Test connection*. Leave *App secret* blank unless you switched on
   "Require App Secret" under App settings -> Advanced.

Facebook uploads images directly, so card posts work from your own machine
as well as the server.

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
   docker compose run --rm --no-deps app python scripts/meta_token.py --threads
   ```

   The Threads use case has its own app secret, shown in its settings.
4. **Settings -> Threads**: paste the token (leave the user ID blank) ->
   *Test connection*.

After that the token looks after itself: the daily job renews it every week,
and Settings shows when it was last renewed and when it expires. If a renewal
fails, Settings says why and the dashboard warns you with two weeks to spare.

Threads fetches images from a URL rather than taking the bytes, so **card
posts to Threads only work on the server** with HTTPS and `PUBLIC_BASE_URL`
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

## 3. Going live

Watch a few dry runs first:

```bash
docker compose logs -f app
```

Every message the app writes -- posts, dry runs, readings, warnings, and
uvicorn's request lines -- is in that one log.

Compose a post scheduled a couple of minutes out and confirm the log shows
`[DRY RUN] would post to ...` at the right second. When you are satisfied, set
`DRY_RUN=false` in `/srv/stacks/posting/app.env` and recreate the app (a plain
`restart` keeps the old environment):

```bash
docker compose up -d app
```

The dry-run banner disappears from the dashboard. Send one real post to each
platform and check it landed before setting up recurring schedules.

## 3a. The news curator (optional)

The curator (DataSpotting/CC-news-curator) hands approved stories to this app.
To let it in:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
nano /srv/stacks/posting/app.env                    # CURATOR_API_TOKEN=<that value>
docker compose stop app                             # the run copy needs the app's fixed address
docker compose run --rm app alembic upgrade head    # adds scheduled_posts.external_ref
docker compose up -d app
```

Put the same token in the curator's settings, with `DROPLET_URL` set to
`http://posting-app:8080` if it runs in Docker on this server (it joins the
`posting-api` network; see the README, "The curator"), or to the public
`https://` address if it runs elsewhere. Nothing else is exposed:
`/api/curator/*` answers only to that token, and with no token set it answers
503.

## 4. Housekeeping

Prune old quote cards, finished posts' uploaded photos and image-post copies
weekly. It reads the database to know which posts still need their files, so it
runs inside the app container (a dry run without `--apply` shows what would
go). From root's crontab:

```cron
0 4 * * 0 cd /srv/stacks/posting && docker compose exec -T app python scripts/cleanup.py --days 30 --apply
```

Back up the database nightly, and `/srv/data/posting/media` and the two env
files with it -- the README, "Backups", has the command. Prune old dumps.

---

## Updating

```bash
cd /srv/stacks/posting
# Back up first (README, "Backups").
git -C /srv/src/CC-SocialPosting pull
docker compose build app
docker compose stop app                             # the run copy needs the app's fixed address
docker compose run --rm app alembic upgrade head
docker compose up -d
docker compose ps
```

Pending posts are rebuilt from the database on startup, so a restart does not
lose scheduled work. A post whose slot passes while the app is down still goes
out if it is within `MISFIRE_GRACE_HOURS`; beyond that it is marked skipped
rather than posted late. The app is given 30 seconds to stop, so a post that is
mid-send when the old container is stopped finishes and is logged first.

## Troubleshooting

**The app will not start.** `docker compose logs app`. A missing secret is
reported by name at startup. `docker compose ps` shows which container is not
healthy; the app waits for MySQL's healthcheck before it starts at all.

**The app stops at startup: "ADMIN_PASSWORD_HASH does not look like an Argon2
hash".** The hash in `app.env` is damaged, usually because its `$` parts were
expanded away by an env file that was not read literally. Copy it again from the
old `.env`, or make a new one; see the README, "Settings".

**`Access denied` from MySQL, or the app cannot connect.** A password with an `@`
or `%` inside `DATABASE_URL` breaks the address: put it in `DATABASE_PASSWORD`
instead. The mysql container refusing to start over a `'` or `\` in a password
is on purpose: MySQL's setup cannot take those two characters. If MySQL's
passwords were changed in `mysql.env` after its first start, they changed
nothing -- MySQL keeps the ones it was created with.

**Login works, then the next page asks again.** `PUBLIC_BASE_URL` is `https://`
while the page is open over plain http (the cookie is Secure). Through the
tunnel it should be the https address; only the restore test uses
`http://localhost:8081`.

**Posts stay pending.** Check the Dashboard's scheduler line. `next wake`
should be the earliest scheduled post. There is no polling loop, so silence in
the log between posts is normal and not a sign of a problem.

**Everything posts as a dry run.** Either `DRY_RUN=true` is still set (or was
changed without `docker compose up -d app`), or that platform has no stored
credentials -- the delivery log says which, in the `reason` field.

**The site is unreachable but the containers are healthy.** `docker compose logs
cloudflared`: the tunnel's credentials, or its ingress not pointing at
`http://nginx:8081`.

**Quote posts are skipped.** The pool is exhausted -- every active quote was
posted inside the cooldown. Add quotes, shorten the cooldown on the series, or
reset a quote's cooldown from the Quotes page.
