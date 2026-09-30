# Notes for future sessions

Conventions and decisions that are not obvious from reading a single file.
See `README.md` for what this is and how to run it, and `docs/` for the
original spec -- this code departs from it in places, and the reasons are
below.

## Environment

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest          # SQLite in temp dirs; no services needed
.venv/bin/ruff check curator
.venv/bin/python -m curator serve   # http://127.0.0.1:8001
```

Run everything from the repository root: `curator` is a package there, and
`python -m curator` needs it importable. Settings come from `curator/.env`
(see `curator/.env.example`), not a root `.env`.

## Where this sits

**It runs on the operator's PC, not the droplet.** The droplet has 1 GB;
Ollama with even a 3B model needs more than twice that, and the operator has a
4070 Ti at home. So collecting, scoring and rating all happen locally.

**Posting belongs to DataSpotting/CC-SocialPosting**, the app on the droplet.
It stays the one thing that holds platform keys and posts. Phase 2 hands it
approved stories (it gains a `POST /api/curator/posts` endpoint, token-guarded,
creating a `news_link` post with `source='news_curator'` -- both values already
exist in its schema). Phase 3 pulls engagement numbers back: the droplet reads
them, since it has the keys and each platform's post id in `post_log`, and this
database keeps them for good as training data. `published_posts` already
exists, empty, so neither phase needs a schema change here.

**The two share no code.** This installs on Windows from `requirements.txt`
with no MySQL driver, Pillow or platform SDKs. Anything both need to agree on
-- the Phase 2 request shape -- is a small HTTP contract, not an import.

## Decisions that will look odd without the reason

**SQLite, although the posting app forbids it.** That app's rule exists
because of `RAND()`, native ENUM/JSON and its UPDATE-based claim. The curator
uses none of them and is single-user; a database server on a Windows desktop
would be pure setup cost. WAL mode is on so the page can read while a scoring
run writes. Tables come from `create_all`; there are no migrations yet, so a
column added later needs one or a manual `ALTER`.

**`combined_score()` in `curator/scoring.py` is the only place a score is
computed.** 0-100: relevance and factuality 40 each (1-5 mapped onto 0-1 so a
1 is worth nothing), trends 20. The spec's formula maxed at 42 against a
threshold of 65. The trend boost is computed by word matching against recent
Google trends rather than asked of the model, so rescoring is repeatable.

**A bad model reply leaves the article unscored; it is never repaired.**
Ollama is asked for a JSON schema, but not every model honours it, so
`parse_reply` checks again: an int 1-5 (a bool is not), a known topic or none.
An invented score would be trained on later.

**Ratings shape scoring through few-shot examples, not fine-tuning (yet).**
`rating_examples` puts the operator's recent high- and low-interest ratings,
with their written reasons, into every prompt. Ratings are append-only -- the
history is the training set -- and rated or posted articles are never pruned.

**Duplicates are matched on a title hash, not title + URL.** The spec's hash
differed whenever the source did, the one case a duplicate check is for.
`title_hash` strips a trailing " - Publisher" (NewsAPI appends it) *before*
folding to ASCII, which would otherwise delete the dash it looks for. Only
within 72 hours: "Fed holds rates steady" next month is a new story.

**NewsAPI articles are credited to the outlet, not the query.** Credibility is
a property of a publisher, so `ingest.publisher_source` creates a `publisher`
source per outlet (never fetched itself). The day's request count lives in
`app_state`, not memory, because collection runs from the CLI, Task Scheduler
and the server as separate processes.

**Feeds are fetched with httpx, then parsed.** feedparser's own fetch has no
timeout, ignores the proxy settings httpx honours, and cannot be pointed at a
mock transport in tests.

**The page has no login, so `web._local_only` guards it.** It binds to
127.0.0.1, but any page open in the operator's browser can still POST to
localhost, and a DNS-rebinding page can read the answers. Requests must carry
a local Host, and a POST with an Origin or Referer must match Host exactly --
port included, so another local dev server is another site. Article URLs are
restricted to http(s) at ingest because they are rendered as `href`, which
Jinja's escaping does not make safe.

**Time formatting avoids `%-I`.** It is glibc-only and raises on Windows;
`curator.timeutils.format_local` builds the hour by hand.

**`requirements.txt` uses ranges, not exact pins -- do not "tidy" them back.**
This installs on whatever Python the operator's PC has, and exact pins broke
the first install on Windows with Python 3.14: `pydantic-core==2.27.2` has no
cp314 wheel, so pip tried to compile it from Rust and died looking for MSVC's
`link.exe`. Floors are the oldest versions the suite passed on (Python 3.11,
`uv pip install --resolution lowest-direct`); caps stop at the next major, and
at 2.1 for SQLAlchemy and 4 for APScheduler, both of which change the API. The
check that would have caught it, worth re-running after touching the file:
`pip download --only-binary=:all: --platform win_amd64 --python-version 3.14
--implementation cp -r requirements.txt -d <tmp>` -- it must resolve with
wheels alone.

## House style

- All datetimes in the database are naive UTC. Convert for display only
  through `curator/timeutils.py`.
- Redirects that carry a message go through `web._redirect`, which encodes
  it: messages are built from user input, and raw a `#` truncates one and an
  `&` splits it.
- Jinja: do not name a template context key `values`, `items` or `keys` --
  Jinja resolves `obj.values` to the dict method before the key.
- The pages use no JavaScript. If some is added, anything concatenated into
  `innerHTML` needs escaping by hand: Jinja's autoescaping never sees it.
- `curator.css` carries `[hidden] { display: none !important }`, because the
  UA rule loses to any element with a display of its own. Keep it.
- Comments explain *why*. The code already says what.

## Testing

Each test gets its own SQLite file in a temp directory (`curator/tests/conftest.py`),
so tests may create whatever rows they like. Network sources are faked with
`httpx.MockTransport` plus the recorded feeds in `curator/tests/fixtures`; nothing
reaches the internet or Ollama.

Reading an attribute of an object expired by `session.rollback()` or
`expire_all()` triggers a lazy load, which cannot run in async code -- capture
ids first. The same goes for relationships not already loaded: query the value
(`rate_article` does this for the score's model version) rather than touching
`article.score` on an object that may have come from the identity map.

Pin the clock: pass `now=` (tests use `conftest.NOW`) to anything that
compares against the current time.
