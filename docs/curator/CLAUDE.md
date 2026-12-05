# Notes for future sessions

Conventions and decisions that are not obvious from reading a single file.
See `README.md` for what this is and how to run it, and `docs/` for the
original spec -- this code departs from it in places, and the reasons are
below.

## Environment

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python -m pytest          # SQLite in temp dirs; no services needed
.venv/bin/ruff check curator pagereader
.venv/bin/python -m curator serve   # http://127.0.0.1:8001
```

Run everything from the repository root: `curator` is a package there, and
`python -m curator` needs it importable. Settings come from `curator/.env`
(see `curator/.env.example`), not a root `.env`. In Docker they come from the
environment instead (`deploy/docker/`); pydantic-settings reads both, and a
missing `curator/.env` is fine.

## Where this sits

**It runs on the operator's home server, in Docker; Ollama stays on their PC.** The droplet has
1 GB, and Ollama with even a 3B model needs more than twice that; the operator's 4070 Ti is in the
PC. The curator first ran on the PC itself; it moved to the home server (Ubuntu, `deploy/docker/`)
so it can collect and post with the PC off, and reaches Ollama over the home network
(`OLLAMA_URL=http://192.168.1.77:11434`). Hence the scoring window and Catch up (below). It still
runs on Windows exactly as before -- every new setting defaults to the old behaviour -- and
development and the tests stay there.

**Posting belongs to DataSpotting/CC-SocialPosting**, the posting app (still called "the droplet"
throughout: it was one, and the code and its CLAUDE.md say so). It now runs on the same home
server; the curator reaches it on the posting stack's internal `posting-api` network at
`http://posting-app:8080`.
It stays the one thing that holds platform keys and posts. The curator hands it
approved stories through its token-guarded `/api/curator/*` (see its CLAUDE.md,
"News curator"): `curator/droplet.py` is the only code here that talks to it.
Phase 3 pulls engagement numbers back: the droplet reads them, since it has the
keys and each platform's `external_id` in its own `published_posts`, and this
database keeps them for good as training data.

**Two tables called `published_posts`, in two databases.** The droplet's has one
row per platform per live post; this one has one row per story, from draft to
sent (`draft_note`, `last_error`, `results` with each platform's outcome). They
never meet; `droplet_post_id` is the link.

**The two share no code.** This installs on Windows from `requirements.txt`
with no MySQL driver, Pillow or platform SDKs. Anything both need to agree on
-- the Phase 2 request shape -- is a small HTTP contract, not an import.

**The three apps link to each other from their headers** (the operator's decision, 2026-11-01:
each app one job -- the posting app posts and reads numbers, this one finds and drafts news, the
metrics app, DataSpotting/CC-CypherMetrics at http://192.168.1.208:8002, does all the analysis).
Here: `METRICS_URL`, and the posting app's `DROPLET_PUBLIC_URL` (never `DROPLET_URL`, which can be a
Docker-internal address a browser cannot open). Blank hides a link.

## Working practice

**Approved changes go straight to `main`** (operator's standing instruction):
no side branches. Nothing deploys by itself -- the operator pulls on their PC,
and the droplet updates on a manual `git pull` -- and git keeps every step
reversible.

## Decisions that will look odd without the reason

**SQLite, although the posting app forbids it.** That app's rule exists
because of `RAND()`, native ENUM/JSON and its UPDATE-based claim. The curator
uses none of them and is single-user; a database server on a Windows desktop
would be pure setup cost. WAL mode is on so the page can read while a scoring
run writes.

**Schema changes are additive, applied by `database._upgrade_schema`** on every
start: `create_all` makes missing tables, then any column or index the models
have and the file lacks is added in place. The operator's database has been in
use since Phase 1 and `create_all` never alters an existing table. A new column
must be nullable or have a server default and cannot be unique or a key --
anything else raises rather than half-applying, and needs a real migration. The
one thing that goes the other way is `database.DROPPED_COLUMNS` and `DROPPED_TABLES`:
short, named lists of what the app no longer has (today `article_scores.factuality`
and the `trend_subreddits` table), dropped at startup by `drop_retired` after SQLite's
online backup copies the file to `<db>.bak-<UTC time>` beside it. Never "any column
or table the models lack": a typo or an older checkout must not be able to delete
data. Dropping a column needs SQLite 3.35+ (recent python.org builds bundle newer)
and says so if not. A
column added this way is NULL on old rows: `seed` fills the new fields it knows
(attribution, a topic's hashtags and Threads topic) where they are still empty,
never overwriting a value.

**`combined_score()` in `curator/scoring.py` is the only place a score is
computed.** 0-100: relevance 40 (1-5 mapped onto 0-1 so a 1 is worth nothing),
trends 20, and 40 for the outlet's outside reliability rating (0-1). The model is
**not asked about factuality at all** (the operator's decision: from a headline and
summary it is a guess, and MBFC says it repeatably): it answers relevance and topic
only, `article_scores.factuality` is gone, and old scores keep their numbers.
`WEIGHT_RELIABILITY` is the one weight to split when a second rater's data arrives. There is no unrated case in
the formula: an unrated outlet's articles are not scored. The spec's formula
maxed at 42 against a threshold of 65. The trend boost is computed by word matching against recent
Google trends rather than asked of the model, so rescoring is repeatable.

**A bad model reply leaves the article unscored; it is never repaired.**
Ollama is asked for a JSON schema, but not every model honours it, so
`parse_reply` checks again: an int 1-5 (a bool is not), a known topic or none.
An invented score would be trained on later.

**Ratings shape scoring through few-shot examples, not fine-tuning (yet).**
`rating_examples` puts the operator's recent high- and low-interest ratings,
with their written reasons, into every prompt. Ratings are append-only -- the
history is the training set -- and rated or posted articles are never pruned.

**The prune keeps what is worth keeping, and drops the rest sooner** (`housekeeping.prune`, the
operator's numbers). Never pruned: stories the operator rated (their own 1-5 -- the automatic
score protects nothing), stories with any post, and ones ticked "Prevent prune". Everything else
goes once older, from when it was gathered, than its kind allows: a copy of a story kept elsewhere
3 days (`COPY_DAYS`; never scored or shown, and its outlet is first written into the kept story's
`also_reported` so "also reported by" survives); an ordinary article `PRUNE_AFTER_DAYS` (10, was
14: the store had reached 14,000, a fortnight's intake); a "For you" recommendation -- best match
ever `FOR_YOU_KEEP_FROM` (75, the top quarter) -- 30 days; and a recommendation the scoring model
judged of lasting interest 180 days, at most `TIMELESS_CAP` (500) of those past 30 days, the
oldest first. `prune --dry-run` counts each kind. **`articles.duplicate_of_id` is indexed for
the prune's sake**: foreign keys are on and the column is `ON DELETE SET NULL`, so without the
index each deleted article scanned the whole table for its copies -- the operator's first prune of
6,800 took a minute (37s for 6,500 in a test, 0.4s with the index). **The tick** (`Article.keep_from_prune`,
`POST /articles/{id}/keep`) holds a story until unticked or until it has a post, when the prune
clears it: the post keeps the story for good anyway. Unticking asks first (`static/js/articles.js`,
the Articles page's one script; without JavaScript the Save button unticks without asking).
**Shelf life is asked in the scoring call itself** (`shelf_life`: "news" or "lasting" --
studies, reports, data, guidance, explainers), so it costs no extra model call; an odd or
missing answer is stored as unknown, never guessed, and unlike relevance it does not make the
score unusable. Scores from before it have none, so those stories count as news. The prune runs
inside `serve` 10 minutes after start-up and then daily (`PRUNE_DELAY_MINUTES`): an
interval job alone first fires a day after start, and the PC is restarted more
often than that. **Every cycle prunes too, when the last prune is a day old** (the `prune`
stage, `jobs.prune_if_due`, `app_state` `last_prune`, shared by every route), because a PC that
collects from the command line or Task Scheduler never ran `serve` and so never pruned. It also drops the photos of rejected or cancelled posts past the
cutoff (their words stay) and deletes any file in `data/media` no post names, after
a day's grace (`housekeeping.PHOTO_GRACE`) for a request that has not committed yet.

**A scoring batch covers every topic, and a run drains the queue** (`scoring.pick_batch`,
`score_pending(drain=True)`). Topics belong to articles, not sources -- local outlets
report world news -- and the model only assigns one while scoring, so an unscored article
has none yet. A batch is chosen by keyword-matching each topic first (newest match, topics
with the fewest candidates served first), then filled newest first; the match only picks the
batch, the model still files each article. A run takes batches until nothing eligible is
left (`SCORE_MAX_MINUTES` can cap it): one batch of 100 per 4-hour cycle was ~600 a day
against ~2,000 arriving, so a day-old story was never reached. The operator wants every
article that can be scored scored, **so there is no age window**. A failure never ends a run:
the article records why (`score_error_kind` ollama / reply / error, `score_error`,
`score_failures`) and is skipped for the rest of the run. Next run, **Ollama failures go
first** (the article was not at fault) and unusable replies go last (so a story the model
cannot read never crowds out fresh ones). Only three Ollama failures in a row stop a run.
`unscored_reason` says why any unscored article has no score (the Articles page shows it
instead of a bare "—"); `scoring_status` / `score --status` count the queue; "Score now" /
`score --article ID` forces one article whatever state it is in. A forced score still needs
the outlet's reliability rating: 40 of the 100 points are that rating and the formula has
no unrated case. `score --compare --models a,b` (`scoring.compare_models`) is how to choose a
model: it runs each over the same already-scored articles (the ones you rated first, then a
spread by topic) and prints each model's score beside the existing one, its seconds per
article (the first answer is loading, so it is left out of the average) and how closely its
relevance tracks your own ratings. It deliberately does not use `_attempt`: that stores scores
and failure marks, and a comparison must write nothing. A model that is not pulled is skipped
with its `ollama pull` line.

**Searches go to Google News, then GDELT, then NewsAPI** (`collection._search`,
`source_type = "search"`, the operator's order). Google's search feed is free,
current and names each item's outlet; GDELT is free for any use and stands in
when Google fails; NewsAPI is only asked with a key (its free plan forbids
production use, and its articles are a day late). A run that needed a backup
records it in `last_error`, so a Google that keeps failing shows. A query is
written as for Google -- words, "phrases", OR, -word -- and `gdelt_query`
adds the parentheses GDELT wants around OR runs; NewsAPI reads it as it is.
Collection still runs every 4 hours: each search asks for the days since it last
ran (`collection.search_days`: `when:1d` normally, up to `when:7d` after the PC was
off), and Google offers these feeds for news readers, not as an API, so a modest
pace is the polite one. A source that fails in a way nobody foresaw (not a
`CollectorError`) is still that source's failure: it is rolled back, its row says
why, and the rest run; `jobs.run_cycle` likewise logs and notes a stage that raises
and goes on to the next. The old per-topic NewsAPI sources are turned
off by `seed` (`RETIRED_NEWSAPI_SOURCES`), never deleted -- articles are
credited through them.

**Google News links are traded for the article's own address when a post is
drafted** (`curator/links.py`), not at collection: two requests per story worth
drafting, not per article. Older ids carry the address in their base64; newer
ones are exchanged the way Google's page script does it (a signature and
timestamp from the article page, then `batchexecute`) -- undocumented, so a
failure only leaves a `draft_note` and the operator pastes the address into the
post's **Link** box. That box is `published_posts.link` (None uses
`article.url`; read through `models.post_link`), and it also takes a gift link
from a subscription. Approving a draft whose link is still Google's is refused.

**Texas sources are named "Texas: ..."**, outlets and state agencies alike (the
operator's ask). Agencies are searches for news of them, because few publish a
feed and none could be checked from where this was written.

**Duplicates are matched on a title hash, not title + URL.** The spec's hash
differed whenever the source did, the one case a duplicate check is for.
`title_hash` strips a trailing " - Publisher" (NewsAPI appends it) *before*
folding to ASCII, which would otherwise delete the dash it looks for. Only
within 72 hours: "Fed holds rates steady" next month is a new story.

**The same story from several outlets is folded into the best-rated copy** (`curator/stories.py`,
run by `score_pending` just before it picks, in its own session and never fatal). Outlets word one
story differently, so the title hash misses it and each copy was scored and draftable. Headlines
from the last 3 days are embedded once (`Article.title_embedding`, float32 bytes, a deferred
column; `EMBED_MODEL`, as for trends) and grouped greedily, leader first -- never "linked to
anything linked", which chains distinct stories that share a name. The leader is the operator's
own (rated or posted, never folded), else the best-rated outlet (so an unrated outlet's story
still gets scored, and the post credits the more reliable source), else one already scored, else
the first seen. A copy joins the first leader at `STORY_MATCH_THRESHOLD` (cosine, default 0.85);
only leaders sharing an uncommon word are compared (`COMMON_WORD_SHARE`), which keeps a window
of ~4,500 at a few seconds in a worker thread. Without the embedding model it falls back to words,
strictly (4 shared and 75% overlap: "school voucher bill" is not "school funding bill"). A folded
copy simply gets `duplicate_of_id` -- so scoring, drafting, the page and prune treat it as any
duplicate -- and its own exact duplicates are repointed, keeping chains one deep. A scored copy
that is folded keeps its score, hidden. The Articles page shows "also reported by ..." on the kept
one, linking to `/?copies=<id>`. `python -m curator stories --dry-run` prints the groups with their
similarity for tuning the threshold; `--days N` (up to `PRUNE_AFTER_DAYS`) folds a backlog.

**A search's articles are credited to the outlet, not the query.** Credibility
is a property of a publisher, so `ingest.publisher_source` creates a `publisher`
source per outlet (never fetched itself), starting at the credibility of any
feed credited to the same name ("The New York Times") or 0.5. The day's request count lives in
`app_state`, not memory, because collection runs from the CLI, Task Scheduler
and the server as separate processes.

**Feeds are fetched with httpx, then parsed.** feedparser's own fetch has no
timeout, ignores the proxy settings httpx honours, and cannot be pointed at a
mock transport in tests.

**`web._local_only` guards the Host and the origin of every POST.** Even bound to
127.0.0.1, any page open in the operator's browser can still POST to
localhost, and a DNS-rebinding page can read the answers. Requests must carry
a local Host -- or, only with a login, one of `CURATOR_ALLOWED_HOSTS`, matched
whole (`192.168.1.208:8001`, port included) -- and a POST with an Origin or Referer
must match Host exactly, port included, so another local dev server is another
site. Allowed hosts are ignored without a password, as defence in depth beside
`serve_problems`.

**On the home server the page has a login** (`curator/auth.py`, `web._login_required`): the
operator reaches it from the home network and WireGuard, and AI agents on the PC share that
network. One password, no users. Standard library only (scrypt; an HMAC-signed cookie), so the
Windows install gains nothing to compile. The hash is written `scrypt:n:r:p:salt:hash`, never
with `$`: Docker Compose reads `$` in an env file as a variable. The cookie carries issue and
expiry times (30 days) and is signed over a fingerprint of the hash too, so a new password or
`CURATOR_SESSION_SECRET` logs every browser out. HttpOnly, SameSite=Lax, Secure only when the
request came over https (the home network is plain http; a Secure cookie would never come back).
Every page and POST needs it; `/static/`, `/login` and `/healthz` (Docker's health check, "ok"
and nothing else) do not. A page request without it is sent to `/login?next=`; a POST or
`/api/*` call gets a 401, never a redirect, since a redirected POST loses its form. The throttle
(`auth.LoginThrottle`) is in memory: 5 failures per address or 20 in all per 15 minutes, the
second because Docker can show every visitor as one gateway address. **Blank
`CURATOR_PASSWORD_HASH` is the old behaviour** (no login, localhost only), and `serve`
(`CuratorSettings.serve_problems`, checked in `cli` and the app's lifespan) refuses a non-local
`CURATOR_HOST` or any allowed host without one. It is checked at serve time, not when settings
load, because `hash-password` must run with the very settings that lack a hash -- that command
also returns before reading settings at all. `_login_required` is registered before
`_local_only`, so it runs after it: a wrong Host is refused before it is asked to log in. Article URLs are
restricted to http(s) at ingest because they are rendered as `href`, which
Jinja's escaping does not make safe.

**Time formatting avoids `%-I`.** It is glibc-only and raises on Windows;
`curator.timeutils.format_local` builds the hour by hand. Times the operator
types or picks go through `timeutils` too: `parse_local_input` and
`quick_pick` work in `APP_TIMEZONE` wall-clock time, then convert to UTC.
"Tomorrow 8am" across a clock change is 8am local, not 24 hours on.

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

**Drafts: the model writes the words, code decides the rest** (`curator/drafting.py`).
Hashtags and the Threads topic come from the article's topic (`post_tags`,
falling back to #News / "News") so they describe the kind of story predictably.
The length budget is the tightest platform whose link sits *in* the post
(`text_budget`: Mastodon counts it as 23; on Facebook and Threads it goes in
the first comment and on Bluesky in a preview card, and costs nothing). The attribution --
"according to <Source.credit>" -- is checked in code: one correction round,
then the draft is kept with a `draft_note` for the operator. Never patched in
and never truncated: the operator's approved text is what later drafts learn
from (`approved_examples` puts it in the prompt), so a silently fixed draft
would teach the fix, not the voice.

**Drafts can use their own model** (`DRAFT_MODEL`, `drafting.draft_client`; blank = `OLLAMA_MODEL`).
Drafting runs a few times a day, so it can be a bigger, slower model than scoring. The scheduled
draft stage, the Draft / Redraft buttons use it; scoring, "Score now", `score --compare` and the
topic naming stay on `OLLAMA_MODEL`. **Scoring deliberately has one model per score**: the operator
declined a second-opinion rescore by the drafting model (it would overwrite the first-pass score
or put two models on one scale, and muddies later training data). `PublishedPost.model_version`
records which model wrote each draft.

**Models can be tried on a draft, live** (`details.model-trial` on each draft card, `posts.js`;
`GET /api/ollama-models`, `POST /posts/{id}/try-model`, `drafting.trial_draft`). The operator ticks
installed models (Ollama's `/api/tags`, embedding models left out) and each writes the draft in
turn -- one GPU, so one at a time -- appearing as it finishes. Nothing is saved: "Use this one" only
fills the post box and the operator still presses Save, so the draft's text and `model_version` are
untouched by trying. **The GPU is cleared before and after each model** (`scoring.free_gpu`: Ollama's `/api/ps`, then an
empty `/api/generate` with `keep_alive: 0` per loaded model), because Ollama keeps a model for minutes and, when two
do not both fit, loads the next partly onto the CPU -- slow and an unfair test (the likely cause of gemma's 37s per
article in the first comparison). It also unloads a model scoring or drafting was using, which reloads on its next use. A trial shares `drafting.prepare_draft` (kind, platforms, link, length budget)
and `write_draft` with the real draft so the two cannot drift; it never resolves a Google News link
over the network for an article post. A summary's trial reads the article (`fulltext.text_for`, kept
for the next model) in the tone picked on the draft, saved or not. The route refuses a model not in Ollama's list, commentary, and non-drafts. **This
is the one Posts feature that needs JavaScript**: results arriving as they finish cannot be a plain
form post. Model output is untrusted text and goes in only through `textContent`.

**Sending wakes the droplet, waits, then submits** (`DropletClient.wake_and_wait`,
`DROPLET_WAKE_SECONDS`, default 10). The operator asked for the buffer: the
droplet never sleeps, but its first request after a long idle spell is the slow
one, and the ping confirms it is up before a post is handed over. A batch wakes
it once. Approve returns at once and sends in a background task
(`app.state.send_tasks`), so the page never hangs on those ten seconds.

**A post's idempotency key is made at draft time and reused on every send.** A
hand-off whose answer was lost is simply sent again; the droplet's unique
`external_ref` turns the second one into "that post already exists". So
`approved` (droplet unreachable) is always safe to retry, from `sync` or the
Send now button. `sending` older than `STALE_SENDING` counts as interrupted
and is retried the same way.

**A scheduled post waits on the droplet, not here** (`/posts/{id}/schedule`).
Scheduling hands the post over at once, with `scheduled_time`, and the
droplet's own one-shot job posts it then; the operator asked for this so the
PC can be off. The wake and pause happen at hand-off, so there is nothing to
wake at post time. `scheduled` means the droplet holds it and its time is still
ahead, and `queued` means it is going out now. `status_for()` decides which,
from `scheduled_for`, on every send and refresh, and `sync` reads both back.
The follow-up polling after a send only waits for `queued` posts. A scheduled
post that could not be handed over stays `approved` and is retried like any
other: if the droplet is unreachable until after its time, the droplet posts
it at once when it is less than 5 minutes late. Any later than that, the
droplet refuses it ("already passed") and it comes back as a draft. The time is
sent with `+00:00`, so the droplet cannot read it in its own zone.

**An edit made on the droplet replaces the approved text** (`posting._take_droplet_edit`).
Once handed over, a post's text, title and platforms can be changed on the
droplet's edit page (not its link or photos). The droplet's status answer then
carries `content` with `edited_at`, and `refresh_statuses` copies it into `text`,
`headline` and `platforms` -- so `approved_examples` learns from what really went
out, per the operator: the final wording is their voice. `body` keeps the model's
draft, and `results["edited_on_droplet"]` marks the post on the Posts page. Without
`edited_at` nothing is copied. The edit is read in the same sync that sees the post
go out, so one made just before it posts is not lost.

**Cancelling a scheduled post makes it a draft again, with a new idempotency
key.** That is the other way to change its words, and the only one here. The old key
now names a cancelled post on the droplet, and the droplet answers a repeated
key with the existing row, so re-approving it under the old key would silently
"succeed" as that cancelled post. Moving the time (`posting.reschedule`) asks
the droplet first and changes nothing here if it refuses, for example once
the droplet has started sending it.

**A refusal goes back to draft; unreachable waits.** `DropletRejected` (a 422:
too long for a platform, no credentials there; or a 400, 409, 413 or 415, the
post itself malformed, `droplet.REFUSED`) returns the post to `draft` with the
reason, because only an edit can fix it. `DropletUnavailable`
(connection, 5xx, a wrong token) leaves it `approved`, because only time or the
operator's config can.

**Each platform chip counts the text plus the link, against that platform's
limit** (`web._counters`, `drafting.link_cost` -- the arithmetic `text_budget`
uses). The link costs nothing where it goes in the first comment or a preview
card, and 23 on Mastodon; hashtags are not counted, as the droplet fits what
has room. Bluesky's card (`LINK_CARD_PLATFORMS`) is used only once the
droplet's `/platforms` reports `supports_link_card`: until then -- an older
droplet, or rules cached before it learnt cards -- the link stays in the text
and is counted, so nothing is drafted to a budget the droplet would refuse.
Rendered by the server, kept live by `posts.js` (Bluesky in graphemes).

**Photos are stored here and uploaded to the droplet only when sent**
(`curator/media.py`, `posting.with_images`). A draft's photos are files in
`data/media`, accepted by their first bytes (no Pillow here; the droplet
decodes them), at most 4 -- Bluesky's and Mastodon's limit. The drop box turns every
photo into a JPEG in the browser first (`photoAsJpeg` in `static/js/image_drop.js`, a copy of the
posting app's): a pasted photo is the clipboard's PNG and a web picture is often WebP under a
`.jpg` name. A real JPEG is kept byte for byte, a GIF as it is, anything else the browser can draw
is redrawn; what it cannot draw (HEIC outside Safari) is left to the server's check. Without
JavaScript the server takes JPEG, PNG, GIF and WebP as before. Every draft button
submits the whole form, so `_save_form` stores a pasted photo whichever button
was pressed. Each photo goes up once, to `/api/curator/media`, and its
`media_id` is kept on the post, so a retried send names it again rather than
uploading twice -- the same reason as the idempotency key. The droplet clears
uploads nothing refers to; if it answers `unknown_images`, those go up again,
once. An older droplet without the media route leaves the post `approved`,
waiting, with a message to deploy the update.

**Outlet ratings are stored per provider, decide what gets scored, and count in the score**
(`curator/ratings/`, `outlet_ratings`). MBFC's free API tier returns its whole database
as a JSON list of dicts, so MBFC is an import of that file (`python -m curator ratings mbfc
--from-file ...`), not a scraper. The file lives in `curator/data/ratings/` (git-ignored with
the rest of `curator/data/`) and is never committed -- it is MBFC's database -- so the tests
use invented records. One row per provider and outlet, never merged: where raters disagree
that is the information, and `retrieved_at` says how stale each is (it moves only when a
rating *changes*; an outlet missing from a newer file is kept). A provider is one
`parse_*(data) -> ParseResult` in `PROVIDERS`; reading, the guard, storing and matching are
shared. MBFC's `Bias` is a category (Questionable, Satire, ...) and `Political Bias` the
lean, stored apart; a blank lean falls back to a `Bias` that is itself a place on the
spectrum. Both scores follow MBFC's published bands. `lean_score` runs -1..+1, the
midpoint of the bias band the label names (Extreme Left -0.9 ... Extreme Right +0.9; the
bands are on a -10..+10 composite). `reliability_score` is 0 (worst)..1 (best) and comes
from `Factual Score` when the file has it (`1 - n/10`; MBFC's number runs 0 best to 10
worst, confirmed against the operator's file), and only otherwise from the middle of the
label's band. The number wins because the label is just the band it lands in, and labels go
stale: in the operator's 11,126-record file 8 disagree (Beijing Review is labelled High
with 6.1, which is Mixed) and 201 have no number. A blank or unmapped label is NULL, never a
nearest guess, and the raw label and number stay so a mapping can be fixed without a
re-download. The dry run lists every label that disagrees with its number, and also
flags every unmapped label, which stands in for a sample file. A repeat import within 300
days needs `--force` (the operator pulls these about once a year; the API tier allows 3 a
month); a dry run is never refused and does not start the clock. Matching
(`ratings.match`) derives a source's ratings each time, in this order: an **alias**
(`curator/ratings/aliases.json`, the operator's own "this source is that outlet", e.g.
"AP News" -> `apnews.com`), the feed host, its articles' hosts (Google News links excluded;
the first group that matches decides, so a roundup feed is not outvoted), a source named
like an address ("AFP.com"), then an exact `name_key` of its name or attribution. There is
no stored feed-to-outlet table to drift. Names are never matched loosely: Google News and
MBFC spell outlets differently ("WSJ"/"Wall Street Journal"), but "Dallas" alone fits
fifteen MBFC outlets, so a near match would sooner or later lend one outlet another's
rating; the join is written down by a person instead. Unmatched sources are listed, busiest
first, with the share of stored articles that come from a rated source -- most unrated
publisher names are one-off outlets (about 2 articles each), so the busy few matter.
`ratings find <words>` searches the stored ratings by name or address. MBFC lists some
outlets as a section of a bigger site (`cbsnews.com/dfw`, `madison.com/wsj`), so a rated
outlet's `domain` keeps its path (`normalise.outlet_domain`) and only an exact alias reaches
it -- a plain `cbsnews.com` feed never picks up a Dallas station's rating.

**An article is scored only when its outlet has a reliability rating** (the operator's
rule, instead of dropping unrated sources). `scoring.eligible_pool` (`_eligible`) joins
`Source.outlet_rating_id` -> `OutletRating` and requires `reliability_score`, so an
unrated outlet's articles stay stored and unscored, sort last, and cost Ollama
nothing -- and they cannot crowd the batch, because they are excluded in SQL, not
skipped after picking. Satire (MBFC's factual "N/A") has no reliability score and so
counts as unrated until rated by hand. `ArticleScore.source_reliability` records the
number the score counted. The prompt carries no trust hint of any kind -- no rating, no
hand-set `Source.credibility` (which stays on the Sources page, unused by scoring), no
factuality in the examples of what the reader liked -- because the model no longer
judges trust and a hint could only bleed into "relevance". Lean is shown on the badge,
not part of the score. Old scores are not recomputed.

**`Source.outlet_rating_id` is a cache of the match, `SourceBridge` is the operator's
decision.** The column exists so the article list can filter on a rating in SQL and the
scorer can skip an unrated outlet without a lookup per article; it is set by
`ratings.link` (`link_source`; `link_unlinked` before each scoring batch for sources with
articles waiting; `link_all` after an import or `ratings link`; and at once for a new
publisher in `ingest.publisher_source`). A *bridge* ("this source is that outlet", made on
the Ratings page by searching the stored outlets) is keyed by `name_key` and points at
the outlet by `(provider, provider_id)`, not a row number, so it covers every spelling that
normalises alike, survives the source row being recreated, and survives a re-import or a
rebuilt database. It is the first thing `match.ratings_for_source` checks, above
`aliases.json` (the repo-committed starter list), so no rule overwrites it. An outlet MBFC
does not rate -- or that the operator judges differently -- gets a hand-entered rating
(`link.set_manual_rating`): its own `manual` provider, `provider_id` the source's name key,
needing a factual label or MBFC's 0-10 number (a number alone picks the label), bridged
exactly like an MBFC outlet and never mixed into another provider's rows. The Ratings page
(`/ratings`) lists unrated sources busiest first with the two actions, and the bridges
with Unlink. The article list shows each outlet's factual band and lean as a chip (or
"unrated", linking to the Ratings page) and filters on it; the filter and the chip both read
`normalise.BAND_SCORE_RANGES` over `reliability_score`, so a row is always shown in the band
it is found under. Run `ratings link` once after updating, and after editing `aliases.json`.

**Topic descriptions are the model's brief, written "Look for: ... Skip: ..."**
`build_messages` puts them in every prompt. `seed` replaces a description only
while it still matches one an earlier seed wrote (`PREVIOUS_DESCRIPTIONS`), so
the operator's own wording on the Sources page is never overwritten.

**A post's numbers come back with every sync, and are kept for good**
(`posting.refresh_engagement`, into `published_posts.metrics`). The droplet reads
each platform's likes, reposts, replies, quotes, views and saves 1, 7, 15 and 30
days after a post went out, and its status answer carries every reading per
platform (`engagement`, plus `live` -- False once the post was deleted from the
account). This copies them all, per platform, as `{"live", "readings": [...]}`, for
posts up to `ENGAGEMENT_DAYS` old; past that nothing changes, so they are no longer
asked about. A droplet too old to report numbers answers without them and nothing
is written. Readings are merged, never replaced (`posting._merge_metrics`): a
platform missing from one answer, or a checkpoint no longer listed, keeps what was
stored. The Posts page shows the latest reading. Nothing reads them into a
prompt yet: they are the training data, waiting for the training.

**A post is one of three kinds** (`published_posts.kind`, `models.POST_KINDS`; None
reads as `article`). `article` shares the story with its link, as before. `summary`
is the model's briefing of the whole article in a chosen tone (below; it replaced the
old two-sentence summary-plus-commentary, and keeps the kind so those posts stay tied
to their stories) and `commentary` is a blank post the operator writes (`drafting.blank_post`, no model); neither sends a link (`link: null`
in the hand-off), and both keep `article_id`, so the story's numbers and rating stay
tied to it. The operator's ask: a link-free post cannot be sent until the story is
rated (`posting.check_ready_to_send`). Every draft shows the rating fields, whatever
its kind and even once the story is rated (the operator's ask: rating is worth doing
from wherever the story is open) -- the same append-only `rate_article`, required
only for the link-free kinds. Only one `article` post per story;
summaries and commentary as many as wanted. `approved_examples` reads only the same
kind, so commentary never teaches an article post to have opinions -- and for a summary
only the same tone.

**A summary is a briefing of the whole article, in a tone the operator picks**
(`drafting.summary_system`, `curator/tones.py`, `curator/fulltext.py`, the operator's
design, 2026-12-04). Connected prose of at most `SUMMARY_MAX` (500) characters, the way
an aide briefs a CEO or a politician -- never a list of highlights -- whatever the
platforms: where one allows less (Bluesky's 300) the draft is made `thread.auto`, so it
goes out as a thread (the operator's choice; revisit if it reads badly). **Tones** are
three styles (Neutral briefing, the default; Bottom line first; Plain-spoken) and six
emotions (sad, angry, happy, hopeful, worried, surprised); an emotion is the account's
voice, and the prompt says the facts and the outlet's credit stay neutral. The key is
`published_posts.tone`, handed over as `summary_tone` and exported; **the posting app has
the same list under the same keys** (`services/summary_tones.py` there). Add a tone,
never rename a key. The tone is not pre-picked from the rating's feelings (the operator
declined). **Checked in code** (`summary_problems`): the draft checks, plus no list lines
or "Key points:", and no number the article does not give; one correction round, then a
note, never a patch. **The article is read in full first** (`fulltext.text_for`): from
the post's Link box (shown for summaries too, labelled as where it is read from; never
sent), else the article's address, a Google News link traded for the article's own.
**Anything less than the whole article is an error starting "Couldn't read full
article"** (the operator's wording), never a summary of a headline: a 401/402/403/451, a
page marked not free (JSON-LD `isAccessibleForFree`) or showing a subscription notice
with under `PAYWALL_TRUST` characters, or under `MIN_TEXT` at all -- and the model is
asked `complete` as a backstop, since a teaser can pass those -- heeded only
under `PAYWALL_TRUST` characters: it called NASA's whole 5,000-character article partial. A new summary that cannot
be read is still made, empty, with the reason as its note, so its Link box can take a
gift link for Redraft. **Only public addresses are fetched**, every redirect checked
(`fulltext.is_public`, the posting app's rule for Bluesky cards): the text becomes a
public post, so a link must not reach the home network. Extraction is the standard
library (`html.parser`: JSON-LD `articleBody`, else the `<p>`s of `<article>`, else all
`<p>`s, never nav/header/footer/aside/figure), so Windows gains nothing to compile.
Newsletters stay private: never summarised or posted.

**A page a site will only show a browser is read by the PC's Chrome** (`pagereader/`, the
operator's decision, 2026-12-05). The Atlantic answered the server 403 for a gift link, and
again with browser headers, while the PC's own Chrome read it whole: the block judges more
than headers. The operator pays for it and chose a real browser over pasting text; a headless
browser in the server image was ruled out (a gigabyte, and likelier to be caught).
`fulltext.fetch_text` asks the reader (`curator/pcreader.py`, `READER_URL` / `READER_TOKEN`;
blank never asks) only after its own request was refused (401/402/403/451, 429/503, a dropped
connection, a timeout) or its text failed `judge` -- `ArticleUnreadable.browser_may_help` --
never for a 404, a non-HTML page or an address that is not public, and only for a summary,
since nothing else fetches full text. What comes back goes through the same `extract` and
`judge`. Every error says whether the PC was asked and why it could not help. **The reader is
its own package, never imported by the curator** (its own `requirements-reader.txt`, FastAPI and
Playwright, run on the PC with `python -m pagereader serve`, started at logon by
`start-reader.cmd` under `pythonw`, which logs to `%LOCALAPPDATA%\PageReader\reader.log` because
there is no console): the server image gains nothing. It drives the *installed* Chrome
(`channel="chrome"`) with its own profile, where the operator logs in to subscriptions once
(`pagereader login`, which starts plain Chrome on that profile: Google's sign-in refuses a
browser Playwright drives), in a real window placed off-screen -- headed, because headless is what
bot checks look for. **It must never become a way into the home network**: a bearer token, the
firewall letting in only the server, the page itself checked public (`guard.why_not_public`),
and inside Chrome every request the page makes routed through `guard.RequestGuard` (public
hosts only, per host once per page), with service workers blocked (their requests skip routing)
and WebSockets refused. One page at a time (one profile), 75 seconds at most. The posting app's
"Summarise this link" asks the same reader the same way.

**The fetched text is kept briefly** (`Article.full_text`, deferred, with `full_text_url`
-- the address *asked for*, so a second tone needs no trip to Google -- and
`full_text_at`). A failure is never kept, so a pasted link is tried at once. **It is
cleared on a fixed schedule**: a cron job every six hours on the clock
(`CuratorScheduler.prune_text`), plus the `prune` stage of every cycle when the last
clearing (`app_state` `last_text_prune`, any route) is six hours old
(`jobs.prune_text_if_due`) -- the operator's "defence" for a restarted server or a PC that
never ran `serve`. Each clearing drops text fetched over `KEEP_FOR` (an hour) ago, so a
drafting session in progress keeps its text and nothing outlives about seven hours.

**The operator's voice: 20 examples and a style note.** `EXAMPLE_POSTS` is 20 (the
operator's number, from 3): the most recent approved posts of the same kind, and for a
summary the same tone, so summaries start with none and learn as they are approved. The
**style note** (Posts page, `app_state` `style_note`, `drafting.style_note`) is the
operator's own rules in plain words, put in every draft and summary prompt. A long prompt
would be cut by Ollama's small default context, silently and from the start, so a
drafting client (`OllamaClient.fit_context`, set by `draft_client` and the trial route)
sends `num_ctx` sized to the prompt (`scoring.context_for`, powers of two from 4096 to
32768) -- never for scoring, which stays as repeatable as it was, since a different window
reloads the model.

**A thread is "---" lines in the text, not a column of parts** (`curator/threads.py`).
The draft box stays one textarea that reads naturally, and the hand-off sends the
parts as `thread`. `published_posts.thread` holds only the settings: `auto` (split
only where a platform's limit makes it too long), `numbered`, and `link` -- `first`
(a card, comment or in the text, as for one post) or `last` (the end of the last
post), the operator's choice per post. The droplet does the splitting and decides
per platform; Facebook and Instagram get the parts joined. A counter shows "thread"
rather than red only where the droplet's `/platforms` reports `supports_threads`.
An edit of the thread on the droplet comes back as `content.thread` and is stored
with the marks again. **Line breaks are normalised to `\n` first** (`threads.normalise`,
also in `apply_edits`): a browser submits a textarea as `\r\n`, and the first cut
of `SPLIT` missed every "---" line because of the `\r` -- the tests had used `\n`,
so only a real form showed it. An em or en dash alone on a line counts too, for
autocorrect. The draft shows the split live under the text box (`posts.js`,
`updateThreadPreview`), and the server renders the same list for a saved draft.

**Each post of a thread can have its own photos, hashtags and Threads topic, set by
directive lines at the top of its part** (`threads.read_part`): `@photo 2` /
`@photos 1,3` (numbers of the attached photos, which the draft page captions
"Photo n"), `@tags #a #b`, `@topic Economy`. They are not words: `parts_of` and
`plain` leave them out, so the text, counters and preview see only what is sent.
A lone post sends no `thread_meta` and is sent as typed: its first line is not
read as a directive, because "@Photos from the scene..." is words and dropping it
unseen sent a post the operator did not write. A first line that is plainly a
directive left behind (`threads.stray_directive`: `@photo 2`, `@tags #a`, a short
`@topic`) is refused by `marker_problems` instead, so the operator decides. The hand-off carries them as `thread_meta`
(aligned with `thread`, left out when nothing is set); a photo no post claims goes
on the first, and a GIF has to be in a post of its own (the droplet's Check says
so). `marker_problems` refuses a photo number the post does not have and a topic
Threads would refuse, before anything is sent. A thread edited on the droplet comes
back with `thread_meta` and `with_marks` writes the directives back. There is no
GIF search here: GIFs attach like any photo, and the search lives on the droplet's
Compose page.

**Links are placed with `[link 1]`, `[link 2]`... markers** (the droplet's rules; see
its CLAUDE.md). Link 1 is the article's (`post_link`), the rest are
`published_posts.extra_links`, sent as `links`. The droplet decides placement per
platform: the article keeps its card, an unplaced link closes the post, a thread never
gets a link comment, and Threads refuses a marker in a thread's first post.
`threads.marker_problems` says the two refusals it can see here -- a marker with no
link, and a marker in the first `---` part with Threads ticked -- before anything is
sent; a split only the droplet makes is caught by Check. The droplet's `warnings`
(hashtags it will leave off; a post of only hashtags is never made) show on each chip.

**A draft can be made into an A/B test** (`curator/ab.py`, `POST /posts/{id}/ab`, the operator's design,
2026-11-23). The posting app holds the tests and compares them (its `/tests`); this makes the two versions
and hands each over with an `ab` note (`ref` shared by both, `label`, `change`, `name`, `description`,
`expectation`), which is the contract -- keep the change keys the same as the posting app's. B is always the
version *with* the thing: for a photo, meme or hashtag test the draft is B and its twin A is made without
(per-post `@photo` / `@tags` lines dropped too); for a wording test the draft is A and the drafting model
writes B in a style the operator picks. **The rewrite is checked in code** (`rewrite_problems`: every
address, `[link n]` marker, hashtag, @mention and number kept, within the platform's length): one
correction round, then a refusal, never a patch, as for drafts. One platform only; a twin gets its own
copies of the photos and a fresh idempotency key; `published_posts.ab` marks both. **A pair is the one
exception to "one post per story shares its link"**: the twin is made here, never through Draft, so that
check is not reached. **Schedule both** (`POST /posts/{id}/ab/schedule`, from either card) saves the card's
edits, checks the twin as it stands, then hands both over `ab_gap_hours` apart (4 by default); which goes
first alternates by a counter in `app_state` (`ab_pairs_scheduled`), so neither version always gets the
second slot. Each can still be approved alone; they are ordinary drafts.

**Instagram is offered once a post has a photo** (`web._platform_choices`), and a
post ticked for it without one is refused before it is sent: Instagram takes
nothing else.

**One post per story shares its link.** `posting.article_post_for` is the check:
Draft refuses a second, and so does switching a summary or commentary to
`article` on Save or Redraft (`posting.check_kind`).

**A refused Approve keeps the edits.** `_save_form` commits nothing itself (the
draft rating included, `rate_article(commit=False)`), applies the words and photos
first and makes the checks only sending needs last; Approve and Schedule commit
what was applied even when they refuse, so "rate the story first" never costs the
operator what they typed. A redraft whose reply is unusable keeps the draft as it
stood, with the note.

**Rejecting a draft is not a rating unless the operator says so.** Turning down
the wording says nothing about the story; the "not worth posting" tick is what
adds a low `ArticleRating` (interest 2, the reason as feedback).

**A rating's "why" is a pick box, with the note optional** (`models.REASON_GROUPS`, flattened
into `RATING_REASONS`; `ArticleRating.reasons`, `articles.reasons_from`; one macro,
`templates/_reasons.html`, for all three forms), so reasons can be counted and, later,
learned from. It is a closed drop-down (`details.reason-picker`) that opens in place with the
groups in three columns, one on a phone; the closed box names the saved reasons. Always open,
the 24 boxes made the form two dozen lines tall. It opens by itself on the clean-up list. Three groups: about the story, how it made me feel, why not. Feelings are
their own group because they point either way -- an infuriating story can be a 5 or a 1 --
so the recommender should read them as describing the story, never as liked or not. A
reason helps it most when it can be spotted in an unrated article's text, since only rated
ones carry reasons. Stored as the label text: add to the list, never reword an entry, or the
old rows stop matching; moving one between groups is safe. `reasons` is `JSON(none_as_null=True)` -- plain JSON writes None as the
text `'null'`, which `IS NULL` does not see. Reasons are enough to make a rating a prompt
example (`scoring.rating_examples`), except `TRUST_REASONS` ("factual", "not factual"), which
never reach the prompt, for the same reason the model is given no trust hint. Ticked reasons
are never dropped unseen: on a draft without an interest, or on a reject without the "not
worth posting" tick, the form is refused with a message. The draft form does not pre-tick an
old rating's reasons, because its interest box starts blank. Ratings made before the list keep
their notes and have no reasons.

**Reasons can be added to a rating already made, in place** (`articles.set_reasons`,
`POST /articles/{id}/reasons`, the "Update reasons only" button), for cleaning up ratings made
before the list existed. It changes only the newest rating's `reasons` -- no new row -- because
a re-rating is dated today, which would make an old judgement look new to anything weighting
recent ratings ("For you" does). The judgement itself stays append-only. A changed interest,
factuality or note with that button is refused, not dropped. `rated=noreasons` lists rated
stories whose newest rating has none (`articles.lacks_reasons`), all time by default, boxes
open; the header counts them. "Newest" is `created_at`, then `id`, everywhere.

**"For you" ranks the week by resemblance to what the operator liked, with no model call per
article** (`curator/foryou.py`, `Article.for_you` 0-100 and `for_you_because`, the `foryou`
stage after `score`, `/?feed=for-you`). Each headline's embedding is compared with three
weighted averages: liked (5 = +1, 4 = +0.6), disliked (2, 1), and the week's pool as the
background; a 3 says nothing, the newest rating of each story counts, and a rating's pull
halves every `HALF_LIFE_DAYS` (180) from its own date. Score = sim(liked) - sim(background) -
0.5 sim(disliked), so **likes alone are enough**: the operator rated mostly what they shared,
with no 1-2s, and wanted recommendations to start anyway and improve as ratings grow. It ranks
only on taste (the operator's choice), and the page shows the usual score beside each match.
The match is a percentile within the pool, so the whole week is re-ranked each run (about 2s
for 14,000 against 300 ratings, in a worker thread) and last run's matches are cleared first.
The pool is this week's originals not rated or posted; the feed also hides any rated or posted
since. It appears at `MIN_RATINGS` (20, the operator's number) with at least one like; before
that the page says how many more are needed. Headlines with no embedding (rated ones older than
the `stories` window) are embedded on the next run; without Ollama it ranks what is already
embedded and says so. "Because you liked ..." names the nearest like for the top
`EXPLAIN_TOP` matches from place `EXPLAIN_FROM` (50) up: below that the nearest like is only the
least unlike. An average is the right model for few, one-sided ratings and needs no numpy;
`foryou --report` holds out the newest fifth of likes and gives their median place against the
week (50 is chance), which is how to tell when logistic regression is worth the switch. Reasons
are not used yet. **The page has three views**: Last 7 days (the live match), Older than 7 days
and Timeless (shelf life "lasting"), the last two by `Article.for_you_best` -- the best match a
story ever had, raised by each refresh and never cleared, since the live match is cleared once a
story leaves the week -- for stories with a best match of 75+, all time by default. "Older than 7
days" is the "in case you missed it" the operator asked for. Not built: "Break your bubble".

**The scoring window: the PC need only be on for it** (`SCORE_WINDOW`, `curator/window.py`). The
operator wants to shut the PC (and Ollama) down outside, say, 07:00-12:00 `APP_TIMEZONE`. The
whole cycle -- the scheduled one, "Run everything now", `python -m curator all` (what Task Scheduler
ran) -- passes `run_cycle(window=True)`: outside the window scoring (story folding is inside it),
For you and the embedding/naming half of trend clustering do not run, and clustering uses its
word fallback (`build_clusters(use_ollama=False)`) without calling Ollama at all. Collection,
trend fetching, sync and prune are untouched. Inside, a second scheduler job
(`CuratorScheduler.window_check`) fires every 30 minutes counted from the window's start (a cron
on `start.minute` and `+30`, so 07:15 means 07:15) and runs score -> For you -> draft only when
the queue has something besides replies the model could not read (those wait for the cycle, or
each check would ask again) and Ollama answers `/api/tags` -- quiet otherwise, so a PC that is off
costs nothing, and the articles are not marked with Ollama failures. A run stops at the window's
end (`score_pending(until=)`, checked per article) rather than failing article after article
when the PC goes off. **Drafting is not in the window** (the operator's call: models are tried
on drafts on a whim): the draft stage runs whenever Ollama answers, and with a window it asks
first and skips quietly if not. A stage asked for by name -- "Score now", Draft, Redraft, Try a
model, For you's Refresh, `python -m curator score` -- is a deliberate request and runs at any
hour. Blank is the old behaviour: everything on the 4-hour cycle.

**Ollama on another machine fails fast** (`scoring.ollama_timeout`, `MAX_REPLY_TOKENS`,
`web.ollama_ready`). After the move the Draft button "timed out": a PC that is off or whose firewall
drops packets never refuses a connection, and `OLLAMA_TIMEOUT_SECONDS` (120) was the connect timeout
too, after up to a minute spent on the droplet's rules and Google's link first. Now connecting gets
`OLLAMA_CONNECT_SECONDS` (10) and only the answer the full timeout; every chat sends `num_predict`,
because Ollama's default is to generate without end and a model drifting inside a JSON schema then ran
to the read timeout; a read timeout says what timed out instead of a bare "ReadTimeout: "; and Draft and
Redraft ask `/api/tags` first (5 s, fresh, never the page's minute-old answer) and refuse at once, before
the droplet or Google is asked, when Ollama does not answer.

**Catch up replaced the Score button** (`POST /run/catch-up`): it scores now unless a scoring run
*finished* today, local time, and otherwise says when it did. Each run is recorded in `app_state`
(`jobs.record_score_run`): `last_score_run` for every run, `last_score_done` only for one that
took the whole queue (not a `--limit` batch) and was not stopped by Ollama failing
(`ScoringReport.finished`; a window closing does count). The Articles page shows the window,
whether Ollama answers (asked with a 2-second timeout and remembered a minute,
`web.ollama_up`, so the page does not wait on a switched-off PC), when scoring last finished,
a later run that stopped early, and when it next runs (`CuratorScheduler.next_scoring`: the
window's next check, or the next cycle without one) -- so the operator can tell whether to
catch up or wait.

**`DRAFTS_PER_CYCLE=0` turns the draft stage off** without a model call or a `/platforms` fetch.
`draft_pending`'s limit used to be `limit or drafts_per_cycle`, which read 0 as "use the
setting"; an explicit `limit` is now taken as given.

**`CURATOR_DATA_DIR` holds everything the app writes** besides `/tmp`: the database (unless
`CURATOR_DB_PATH` says otherwise), `media/`, and `ratings/` (`ratings mbfc --from-file NAME` looks
there when `NAME` is not found as given -- in Docker the working folder is the app, read-only).
Each defaults to the other's folder, so an old `.env` with only `CURATOR_DB_PATH` keeps its photos
beside the database. **The Docker image** (`deploy/docker/`) runs as uid 10001 on a read-only root
with a tmpfs `/tmp`, `PYTHONDONTWRITEBYTECODE` because nothing may write `.pyc`, and compose pins
the data paths and the bind address so the env file cannot move them. Its `egress` network is
the stack's own (the operator's rule: containers on one network reach each other, so each stack
keeps its own way out) with no subnet pinned; `posting-api` is the posting stack's, internal. The
operator's nightly backup runs SQLite's online backup through `docker compose exec`, which works
with WAL on and the app running.

**The metrics app pulls a read-only export from here** (`curator/export.py`, `GET /api/export/posts`
and `/ping`, 2026-11-09): every post handed to the posting app (`droplet_post_id` set) with what only
this app knows -- the operator's newest rating (interest, factuality, reasons), the outlet's credit and
outside rating (band from `normalise.band_for_score`, lean), the story's score, relevance and shelf
life, hours from the story's own time (else when gathered) to the post, the post's kind, and whether
the model's draft was changed (`body` vs `text`). The metrics app joins it to the posting app's posts
on that id and reads it all every day, since a rating can come long after the post. Its own bearer
token, `METRICS_API_TOKEN` (`hmac.compare_digest`; 503 unset, 401 wrong), never the login and never
`CURATOR_API_TOKEN` (this app's key to the posting app). The export is exempt from the login cookie;
`_local_only` lets a GET to it through from any Host *only with that token*, because the metrics app
calls it by its Docker name (`curator:8001`) and the Host check exists to stop browsers, which do not
have the token. A contract with the metrics app: add fields, never rename or remove one alone.

## Finding, trending and removing

**Deleting a source takes its articles with it, behind a tick** (`curator/sources.py`).
A source with articles used to be undeletable. Now `delete_source` clears
duplicate links, post links (`PublishedPost.article_id` -> NULL: a post outlives its
story), ratings and scores explicitly -- not left to `ON DELETE`, which SQLite
only honours with foreign keys on -- then the articles, then the source. The name
goes into `app_state` (`deleted_sources`) and `seed` skips it, or the next `seed`
would put back everything deleted on purpose. `ingest.store_articles` skips an
article credited to a deleted publisher, or the next search naming that outlet
would make it again; adding a source by that name on the Sources page takes it
off the list (`sources.forget_deleted`). A deleted *search* source's publishers
are separate rows and stay.

**Article search is smarter `LIKE`** (`articles.parse_search`): every word, any order,
over title, summary and the outlet's name or credit; `"phrases"`; `-exclusions`. `%`/`_`
are escaped. Summary and attribution are `COALESCE`d: `NOT (NULL OR ...)` is NULL and
silently dropped every article without a summary from an exclusion. A search with no
explicit `days` looks at all time. **The agency filter prefers an exact name or credit**
("AP" must not also pull in "Appalachian News") and falls back to a partial match.

**Web search shares `collection.search_web` with the Sources page's searches** (Google
News, GDELT, NewsAPI in the operator's order), taking `days` for the window. Results are
only kept when ticked (`/search/save`, the rows round-trip as repeated hidden fields),
through `store_articles`, credited to the result's outlet or to a "Web search" publisher
source. Kept articles are scored only if the outlet has a rating, as always.
**The search page shows only results whose address `normalise_url` accepts** (`search_page`).
Each result becomes an `href` there before ingest sees it, so a `javascript:` address from a
search service would have run in the logged-in page; ingest's own http(s) rule came too late.

**Trends are per platform, never merged** (`collectors/trend_feeds.py`, `curator/trends.py`).
`Trend.source` is the board key (`bluesky`, `mastodon-links`, `googlenews-nation`, ...);
`category` (news / politics / local / general) is what the lenses filter on and comes from the
platform where it says (Bluesky) or from the feed (Mastodon links and Google News headlines are
news by nature, a Google News local section is local). `url` is set only for a trend that is
a story or post; **those never feed `trend_boost`** (`scoring.recent_trends` requires
`url IS NULL`) -- an article would "match" the headline it was fetched for. Each feed
fails on its own (`trends_status.feeds`), and `TREND_SOURCES` picks them; a name in it the app
no longer knows is passed over, so an old env file cannot stop the run. The response shapes
(Bluesky `getTrends`/`getTrendingTopics`, Mastodon `/api/v1/trends/*`, Google News section RSS)
are written from documentation: nothing was reachable here, so they have only run against fakes.
Views: news (news + politics), **local on its own tab** (the operator's choice, so city news
never mixes into national news), everything, and across platforms.

**Local boards are Google News's local sections** (`trend_feeds.google_news_local`,
`news.google.com/rss/headlines/section/geo/<place>`), one per place in `GOOGLE_NEWS_LOCAL`
(default Austin), keyed `googlenews-local-<place>`, fetched with the other `googlenews` boards.
The place is used as written (only spaces tidied), since it goes into Google's address and the
label. Only run against fakes when written.

**Reddit was removed, not paused** (2026-12-04, the operator's call). Reddit ended its RSS on
13 November 2026 (every feed answers 404 with an empty Atom "Not Found", confirmed from the
home server), already sent anonymous JSON to its login page, closed its API to new apps on
31 October 2026, and plans to end public API access in March 2027. Every path left is scraping,
ruled out on the same grounds as X. The subreddit boards were the Local tab's only source, hence
the Google News local boards. Do not bring it back without a sanctioned way in.

**Topics on several boards are `TrendCluster`s** (`curator/crosstrends.py`, run at the end of the
`trends` stage; never fatal). Each item is embedded once (`Trend.embedding`, Ollama `/api/embed`,
`EMBED_MODEL`), linked to items on *other* boards at `CROSS_MATCH_THRESHOLD`, and the chat model
names each group (<= 6 words) and lists members that are not about it; a chat failure keeps the
group under the shortest member name. Two items of one board are never linked directly. Ranked by
distinct platforms, then boards. **Without the embedding model it falls back to shared significant
words** (`group_by_words`) and the page says so, with the `ollama pull` command. Clusters are kept
`TREND_WINDOW` (48h) so scoring can use them: `cluster_trends` feeds `trend_boost_for` (full boost
at `WIDE_TREND_BOARDS`+ boards, a lesser one at two). That does not break the rule that story and
post trends never feed the boost: a cluster label is a short topic name, not a headline an article
was fetched for. The page shows a badge on matching articles (`trends.match_articles`) and a
*Trending widely* box above the per-platform ones. The Ollama embedding response shape is from its
documentation and has only run against fakes. **X/Twitter is deliberately not built**: its trends
API is paid-only as far as is known and scraping it is blocked; revisit only with paid access.

**Memes and quote cards are made in the posting app, in a popup that hands the picture
back.** The makers are browser code (and the card needs Pillow) on the droplet, and the
two apps share no code, so there is no copy here. A draft's "Make a meme / quote card"
buttons (`data-maker`, `droplet.compose_url(send_back=True)`) open the posting app's
Compose page as a popup with `return=1`; its maker then `postMessage`s the finished
`File` to this page, and `posts.js` adds it to that draft's photos through
`initImageDrop(...).add` -- uploaded at send time like any photo, so the draft keeps its
rating, idempotency key and numbers. It listens only for the popup it opened
(`event.source`), from the droplet's origin (`#maker-config`, `droplet.droplet_origin`).
**Both use `DROPLET_PUBLIC_URL`, not `DROPLET_URL`**: on the home server the API address is
internal to Docker (`http://posting-app:8080`) and means nothing to a browser, while the popup
comes from `https://post.cypherreport.com`. Blank, the public address is `DROPLET_URL`, as before.
Everything the curator itself calls (hand-offs, status, `/health`) stays on `DROPLET_URL`.
The droplet must have `CURATOR_ORIGIN` set to this page's origin or it will not send
anything back. The popup can make several: the posting app's maker offers "Add, then make another" and keeps
the popup open, so `posts.js` keeps listening to it until it is closed. The Articles page has no draft form, so its buttons are plain links that
open Compose (no `return`); make the draft first to get the picture attached. An iframe
is not possible: the droplet sends `X-Frame-Options: SAMEORIGIN`.

## Not built yet

**Learning from engagement.** Planned in `docs/handoff-training.md`, including the
operator's requirement that it be resilient to the many posts with no engagement.

**Influencer topic.** The operator is still researching which source to use; it is
noted in the README. Wanted, but news feeds rarely cover influencers, so it
needs its own source: a `youtube` source type (channel RSS at
`youtube.com/feeds/videos.xml?channel_id=...`, or the YouTube Data API for
search), added to `SOURCE_TYPES` and `Source.is_fetchable` and fetched in
`collection._fetch` like the others. Video titles and descriptions then score
like articles. Add the topic only once that source exists, or it is a topic
nothing can ever match.

## House style

- All datetimes in the database are naive UTC. Convert for display only
  through `curator/timeutils.py`.
- Redirects that carry a message go through `web._redirect`, which encodes
  it: messages are built from user input, and raw a `#` truncates one and an
  `&` splits it.
- Jinja: do not name a template context key `values`, `items` or `keys` --
  Jinja resolves `obj.values` to the dict method before the key.
- The pages work without JavaScript; only the Posts page adds some
  (`static/js/posts.js` for live counts, `image_drop.js` for pasting photos),
  and the Articles page one script (`articles.js`: the Prevent prune tick saves
  itself and asks before unticking); everything they do the server also does on submit. Build DOM with
  elements and `textContent`, never `innerHTML`: Jinja's autoescaping never
  sees what a script writes.
- `curator.css` carries `[hidden] { display: none !important }`, because the
  UA rule loses to any element with a display of its own. Keep it.
- Link static files through `static_url('...')`, never a bare `/static/...`: it adds the
  file's modification time as `?v=`, so a pull that changes a file changes its address.
  Without it the operator's browser kept the old stylesheet after an update.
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
compares against the current time. The article page filters to the last 7 days
by the *real* clock, so a test that loads `/` with articles dated at the fixed
`NOW` must ask for `/?days=0`; three tests failed on their own schedule until they did.
Scoring tests need a source with a rating (`conftest.make_rated_source`), because an
unrated outlet's articles are not picked.
