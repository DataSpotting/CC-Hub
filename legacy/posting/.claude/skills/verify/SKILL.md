---
name: verify
description: Build, launch and drive this app to observe a change at its real surface (HTTP, and a browser for anything built in JS). Use when verifying a diff rather than running the test suite.
---

# Verifying a change in this app

The surface is HTTP on `127.0.0.1:8080`, plus a real browser for anything the
templates assemble in JavaScript. Tests do not count as verification here —
the preview tables, the scheduler's startup path and the platform adapters
all behave differently in a running process.

## Bring it up

```bash
# MySQL (the repo's docker-compose needs a daemon; on a bare container:)
mkdir -p /run/mysqld && chown mysql:mysql /run/mysqld
nohup mysqld_safe --user=mysql --port=3307 &
mysql -e "CREATE USER IF NOT EXISTS 'smp'@'127.0.0.1' IDENTIFIED BY 'devpass';
          GRANT ALL PRIVILEGES ON *.* TO 'smp'@'127.0.0.1' WITH GRANT OPTION;"
mysql -e "CREATE DATABASE social_media_posting
          CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"

# The app refuses to start without all three secrets.
.venv/bin/python scripts/gen_secrets.py --password "verify-password-1234" \
  | grep -E '^(CREDENTIAL|SESSION|ADMIN)' > .env
cat >> .env <<'ENV'
DATABASE_URL=mysql+asyncmy://smp:devpass@127.0.0.1:3307/social_media_posting
APP_TIMEZONE=America/New_York
DRY_RUN=true
ENV

.venv/bin/python -m alembic upgrade head
./scripts/devserver.sh restart      # log with: ./scripts/devserver.sh log 40
```

Log in for a cookie jar; every page needs it:

```bash
curl -s -c jar.txt -X POST localhost:8080/login -d "password=verify-password-1234"
```

## Gotchas that cost time

- **The login throttle locks you out after 8 wrong passwords for 5 minutes.**
  It is in-process, so `./scripts/devserver.sh restart` clears it.
- **`git stash push templates/` is a no-op** when templates are committed. To
  drive a before/after use `git checkout <base> -- templates/`, restart, then
  `git checkout HEAD -- templates/`.
- **`pkill -f <script>` matches your own shell** and kills the Bash tool call.
  Write the pid to a file and `kill "$(cat pidfile)"`.
- `post_now=on` on `/compose` runs the send inline, so the outcome is in
  `post_log` by the time the response returns. Much faster than waiting for a
  scheduled fire.

## Browser (for anything built in innerHTML)

Playwright from pip expects a newer build than `/opt/pw-browsers` has. Launch
the preinstalled one explicitly:

```python
await p.chromium.launch(
    executable_path="/opt/pw-browsers/chromium-1194/chrome-linux/chrome",
    args=["--no-sandbox"])
```

Store a quote whose text is `<img src=x onerror="window.__pwned=1">`, drive
`/automation` → check the bluesky box → click `#preview-btn`, then read
`window.__pwned`. Non-zero means the escaping regressed.

## Driving a platform adapter without real credentials

`DRY_RUN=false` plus a stub PDS on another port, saved through the Settings
form as Bluesky's `service_url`. The atproto client is fussy: `createSession`
must return a **well-formed three-segment JWT** for `accessJwt`, and every
`GET` must return at least `{"did", "handle"}` or the profile model rejects
it. Once past that, any `POST /xrpc/...` can return the XRPC error you want
(`{"error": "RateLimitExceeded", "message": ...}` with the matching status)
and you can read the resulting `post_log.status` / `http_status_code` and
whether `scheduled_posts.status` went back to `pending` (a retry).
