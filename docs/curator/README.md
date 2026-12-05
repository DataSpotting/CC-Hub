# News Curator

Collects news from RSS feeds and Google News searches, scores each article with a local
LLM through [Ollama](https://ollama.com), and learns what you care about from
your ratings. It runs on **your own PC**, not the droplet: the droplet has
1 GB of memory, and even a small Llama model needs more than twice that.

**Phase 1:** collect, score, browse and rate, all on your machine.
**Phase 2 (built):** high-scoring stories become draft posts; you edit and
approve them, and they are handed to the posting app on the droplet
([CC-SocialPosting](https://github.com/DataSpotting/CC-SocialPosting)),
which is the only thing that ever posts. **Phase 3:** engagement numbers for
posted stories come back from the droplet into this database, as training
data, along with LoRA fine-tuning.

```
Your PC                                             Droplet
  RSS · Google News (GDELT, NewsAPI as backups) · Google Trends ─► collect
  Ollama (localhost:11434) ──────► score 0-100
  http://127.0.0.1:8001 ─────────► you rate, edit drafts, approve
  curator/data/curator.db  (everything, kept)
                  ── approved post ─────────────►  posting app → platforms
                  ◄── engagement (Phase 3) ────
```

**On a home server instead:** the curator also runs in Docker, with Ollama left
on the PC and a login on the page. See [`deploy/docker/README.md`](deploy/docker/README.md).

## Setup (Windows)

Needs Python 3.11 or newer (tested on 3.11 and 3.14). From the repository
root, in PowerShell, one command per line:

```powershell
# 1. Ollama: install from https://ollama.com/download, then
ollama pull llama3.2

# 2. Python
py -m venv .venv-curator
.venv-curator\Scripts\pip install -r requirements.txt

# 3. Config
copy curator\.env.example curator\.env
#    optional: a NewsAPI key in NEWSAPI_KEY, as a last backup for searches

# 4. Starting topics and sources
.venv-curator\Scripts\python -m curator seed

# 5. Run it
.venv-curator\Scripts\python -m curator serve
```

Open <http://127.0.0.1:8001> and press **Run everything now**. While
`serve` is running it collects, fetches trends and scores every 4 hours on its
own (`COLLECT_INTERVAL_MINUTES`).

On macOS or Linux the same steps work with `python3` and `.venv-curator/bin/...`.

**Updating:** `git pull`, then run the `pip install -r requirements.txt` line
again. The venv does not need recreating.

**If pip starts compiling something** -- *"Building wheel for …"* followed by
*"link.exe not found"* or a Rust/cargo error -- one dependency has no
ready-made build for your Python version yet, and pip fell back to building it
from source, which needs Microsoft's C++ tools. Don't install those. Run
`.venv-curator\Scripts\python -m pip install -U pip` and try again; if it
still happens, a brand-new Python release is ahead of its packages, and
`py -3.13 -m venv .venv-curator` (the previous release) gets you going.

To have it start with Windows, add a Task Scheduler task "At log on" that
runs `.venv-curator\Scripts\python.exe` with arguments `-m curator serve`
and the repository folder as *Start in*. (Not `pythonw.exe`: it has no
console, and the server's logging expects one. This has not been tried on
Windows yet.)

## Commands

All run from the repository root.

| Command | Does |
|---|---|
| `python -m curator serve` | The web page, with the hourly schedule inside it |
| `python -m curator hash-password` | Make the two login settings, `CURATOR_PASSWORD_HASH` and `CURATOR_SESSION_SECRET` |
| `python -m curator all` | One collect → trends → score → For you → draft → sync run, then exit (keeps to `SCORE_WINDOW`, like the schedule) |
| `python -m curator collect` | Fetch every active source |
| `python -m curator trends` | Fetch every platform's trending list |
| `python -m curator score` | Score every waiting article, in batches of `SCORE_BATCH_SIZE` (whatever the time: asked for by name) |
| `python -m curator score --limit 50` | Score one batch of 50 |
| `python -m curator score --status` | What is waiting, and what is not queued and why |
| `python -m curator score --compare --models a,b --limit 20` | Try models on articles already scored, side by side; writes nothing |
| `python -m curator score --article 123` | Score that one article now, whatever state it is in |
| `python -m curator draft` | Write draft posts for articles scoring `SUGGEST_THRESHOLD`+ |
| `python -m curator sync` | Send approved posts waiting for the droplet; read back results, scheduled posts included |
| `python -m curator stories --dry-run` | Show which articles are the same story from several outlets (`--days N`, default 3); without `--dry-run` it folds them into the best-rated copy |
| `python -m curator foryou` | Rank this week's articles for the For you feed (each run does this after scoring) |
| `python -m curator foryou --report` | How well For you finds your newest likes when it has not seen them; writes nothing |
| `python -m curator prune --dry-run` | Count what the prune would remove, by kind: copies after 3 days, ordinary articles after `PRUNE_AFTER_DAYS` (10), For you picks after 30, lasting ones after 180. Without `--dry-run` it prunes (`serve` and every run cycle do this daily) |
| `python -m curator seed` | Add the starting topics and sources (safe to re-run) |
| `python -m curator ratings mbfc --from-file curator/data/ratings/mbfc_all.json --dry-run` | Read an outlet-ratings download and report what is in it; drop `--dry-run` to import (about once a year; `--force` to repeat). A bare file name is also looked for in the data folder's `ratings` |
| `python -m curator ratings match` | Which sources have an outside rating, and which do not (busiest unrated first) |
| `python -m curator ratings link` | Re-tie every source to its rating (after an import or an alias change; an import does this too) |
| `python -m curator ratings find pbs "express news"` | Search the stored ratings by outlet name or address, to find what MBFC calls an outlet |

`collect`, `trends`, `score`, `all` and `prune` take `--dry-run`, which
fetches and reports but writes nothing (a dry run skips drafting and sending).

## Outlet ratings

Media Bias/Fact Check's free API tier returns its whole database as one JSON
file. Save it as `curator/data/ratings/mbfc_all.json` (`curator/data/` is not
committed), run the command above with `--dry-run` first and read the report:
it lists every label in the file, flags any it cannot map, and lists the outlets
whose factual label disagrees with their own number (MBFC's number runs 0 best to
10 worst, and the number is what is used). Ratings are stored per provider and outlet and are
matched to your sources by your own links, alias, domain, then exact name.

**What the ratings do.** An article is scored only when its outlet has a reliability
rating, so articles from unrated outlets stay stored but unscored (they sort last). The
rating is the trust part of the score: 40 of the 100 points (the model's own
factuality guess no longer counts). On the **Ratings** page, each unrated source can be **linked** to the MBFC outlet
it really is (names differ: "AP News" is "Associated Press"), or **rated by hand**. Either
is remembered by name, so future articles from that source are scored automatically. The
Articles page shows each outlet's factual band and lean, and filters on them. After
updating, or after an import, run `python -m curator ratings link` once so existing
sources are tied to their ratings. `curator/ratings/aliases.json` is a starter list of
name matches; the Ratings page is where you add your own.

## Posting

**Setting it up** (once): in the posting app's `.env` on the droplet, set
`CURATOR_API_TOKEN` to a long random value, run its migrations and restart it
(its `deploy/DEPLOY.md`, section 8a, has the commands). Then in
`curator/.env`:

```
DROPLET_URL=https://your.posting.app.domain
CURATOR_API_TOKEN=<the same value>
```

`DROPLET_URL` is where the curator calls the posting app's API. When that is an
internal address (`http://posting-app:8080` inside Docker), set
`DROPLET_PUBLIC_URL` to the address a browser opens it at, for the meme and
quote-card popup. Left blank, it is `DROPLET_URL`.

and restart `serve`. The **Posts** page says so if either is missing.

**The flow:**

1. **Drafts are written for you.** After scoring, every article scoring
   `SUGGEST_THRESHOLD` (65) or more gets a draft, and so does any article you
   press **Draft a post** on. The model writes one or two factual sentences
   that end "…, according to <outlet>." A draft that leaves the outlet out is
   flagged for you rather than patched. Next to **Draft a post**, **Draft a
   summary** reads the whole article and writes a briefing of up to 500
   characters in the tone you pick beside it (Neutral briefing, Bottom line
   first, Plain-spoken, or sad, angry, happy, hopeful, worried, surprised); a
   paywalled or unreadable article says "Couldn't read full article" instead,
   and the draft's Link box takes a gift link to try again. A site that shows
   its articles only to a browser (The Atlantic) is read by the **page reader**
   on your PC, a real Chrome logged in to your subscriptions
   (`pagereader/README.md`). **Write my own**
   opens a blank post for your own thoughts. A **style note** on the Posts page
   holds rules every draft and summary follows. Neither sends the
   article's link, and both stay tied to the story. The story must be rated
   before either goes out; the draft has the rating fields for that.
   - **Threads:** a line of `---` starts the next post of a thread. Or tick
     **Make it a thread where it is too long**, and it splits only on the
     platforms where it doesn't fit. Bluesky, Mastodon and Threads post a
     thread; Facebook and Instagram get it as one post. You choose whether the
     link goes on the first post or the last.
   - **Links:** type `[link]` where the article's link should go. Put more
     links in **More links** and place them with `[link 2]`, `[link 3]`.
     The article keeps its preview card. Links you don't place go at the
     end. Threads takes no link in a thread's first post.
   - **Hashtags** that won't fit on Bluesky or Mastodon are left off (Check
     says which), never put in a post of their own.
   - **Instagram** is offered once a post has a photo.
2. **You edit it on the Posts page.** Check the text, the hashtags, the
   Threads topic and the platforms. **Check** asks the droplet whether each
   platform would take the post, with its real character count.
3. **Approve & post.** The curator pings the droplet, waits
   `DROPLET_WAKE_SECONDS` (10), then hands the post over. The droplet posts
   within a second or two, and the **Sent** tab shows each platform's result.
   If the droplet can't be reached, the post waits and is sent on the next
   cycle, and it can never be posted twice.
4. **Or schedule it.** Under the draft, pick a date and time (in
   `APP_TIMEZONE`) and press **Schedule**, or use a quick pick: **In 1 hour**,
   **Tonight 7pm** (tomorrow's, once 7pm has passed) or **Tomorrow 8am**. The
   post is handed to the droplet straight away, with the same wake and pause,
   and the droplet posts it at that time. Your PC can be off by then. The
   **Scheduled** tab lists what is coming, soonest first. There you can
   **change the time**, or **cancel**, which withdraws the post from the
   droplet and puts it back in Drafts. To change the words, cancel, edit,
   and schedule again.
5. **Reject** takes a reason. Tick "not worth posting" to also record a low
   rating for the story; leave it unticked if it was only the wording.

**What a post looks like on each platform:**

| | The link | Hashtags | Topic |
|---|---|---|---|
| Bluesky | in the post | as many as fit in 300 | — |
| Mastodon | in the post (counts as 23) | as many as fit in 500 | — |
| Facebook | **first comment** | yes | — |
| Threads | **first reply** | none (Threads uses its topic) | one, e.g. "Economy" |

Facebook has been testing a cap of two link posts a month for Pages that do
not pay for Meta Verified, while links in comments are not capped, and both
Facebook and Threads are widely reported to show link posts to fewer people.
Change `LINK_IN_COMMENT_PLATFORMS` if you see otherwise. The comment needs two
extra permissions on the droplet's Meta tokens: `pages_manage_engagement`
(Facebook) and `threads_manage_replies` (Threads). If a comment fails, the post
is still up and the Sent tab says to add the link by hand.

**Hashtags and the Threads topic come from the story's topic**, set on the
Sources & topics page (e.g. Federal Reserve Policy → `#Economy
#FederalReserve`, Threads topic "Economy"). A story with no topic gets `#News`
and the topic "News". Threads allows one topic per post; pick ones that already
have activity in the app. The outlet's name comes from each source's **Credit
as** field ("NPR" for "NPR World").

**Your edits teach the drafts.** Each new draft is shown your last few
approved posts, as you edited them, as examples of your voice.

## How scoring works

The model answers two things per article, constrained to a JSON schema:
**relevance** to your topics (1–5) and which **topic** it belongs under. It is
not asked whether the article is trustworthy: from a headline and a summary that
is a guess, so the trust points come from the outlet's Media Bias/Fact Check
rating instead. The rest is computed in code so it is repeatable:

```
combined = 40·(relevance−1)/4 + 40·reliability + 20·trend_boost     (0–100)
```

`reliability` is the outlet's MBFC factual-reporting number turned into 0–1
(`1 − n/10`, where MBFC's 0 is best), or the middle of its label's band if the
file has no number. An outlet with no rating has no reliability, so its articles
are not scored; see **Outlet ratings**. The 40 is one constant
(`WEIGHT_RELIABILITY`) to split between raters if you add another one.

`trend_boost` is 1.0 when every word of a top-10 Google trend appears in the
article, less for lower-ranked trends. The spec's version of this formula
maxed out at 42 while its "suggest" threshold was 65; this one reaches 100.

**Your ratings teach it before any fine-tuning.** Each scoring prompt
includes your three most recent high-interest and three low-interest ratings
*with the reason you wrote*. So the "Why?" box is the part that matters:
"primary source, Fed's own words" teaches far more than a bare 5.

A reply that is not valid, or has a value out of range, leaves the article
unscored rather than guessing — a made-up score would be trained on later.
If Ollama is not running, the run stops at the first article and says so.

**The scoring window.** With Ollama on a PC that is not always on, set
`SCORE_WINDOW=07:00-12:00` (in `APP_TIMEZONE`). Outside those hours the schedule
skips scoring, story folding and For you, and matches trends across boards by
shared words. Collection, trends, sending and pruning carry on. Inside the
window it checks every 30 minutes and scores whatever is waiting, if Ollama
answers. A run stops when the window closes, and the next window carries on.
Drafting runs whenever Ollama answers. The Draft, Redraft, Try a model and
**Score now** buttons work at any hour, provided the PC is on. Blank keeps
scoring on the 4-hour cycle.

**Catch up** (Articles page) scores everything waiting, unless a scoring run
already finished today. It replaces the old Score button. Beside it the page
shows the window, whether Ollama answers, when scoring last finished and when it
next runs. `DRAFTS_PER_CYCLE=0` turns the draft stage off.

## Choosing a model

`llama3.2` (3B) is fast and fine to start. A 16 GB GPU also runs models that
judge noticeably better: `ollama pull llama3.1:8b` or `ollama pull
mistral-small`, then set `OLLAMA_MODEL` in `curator/.env`. The model name is
stored with every score and rating, so you can compare later.

## Sources

The Sources page lists every source with its last check and last error — a
feed that moved shows up there rather than silently going quiet. The starting
feed URLs could not be checked from the environment this was written in, so
look at that page after the first run and fix or switch off any that fail.

- **RSS** is free, unlimited, and the backbone.
- **Searches** (the *search* sources, one per topic and one per Texas state
  agency) ask Google News's free search feed for the last day. If Google
  fails a search asks GDELT, then NewsAPI if `NEWSAPI_KEY` is set, and the
  Sources page says which it used. Articles are credited to the outlet that
  published them (listed as *publisher* sources, starting at the credibility
  of a feed credited to the same name, else 0.5). Google's links point at
  Google, so when a post is drafted the curator works out the article's own
  address; when it cannot, the draft says so and the post's **Link** box
  takes it (or a gift link from a subscription).
- **Trending** is kept per platform, never merged (`/trends`, and a news &
  politics panel beside the articles): Bluesky's trending topics (it tags each
  with a category), Mastodon's shared news links and hashtags, Google News's top
  U.S. and World stories, and Google Trends' searches. The page opens on *News &
  politics* and has *Local* and *Everything* views. Choose platforms with
  `TREND_SOURCES`. Only search-term
  lists (Google, Bluesky, hashtags) feed the score's trend boost; stories and
  posts are listed but not counted. None of these was reachable where this was
  written, so check each list on your PC, and a platform that fails says so on
  its own board.

## Models

`OLLAMA_MODEL` scores articles (and names trending topics); `DRAFT_MODEL`, if set, writes drafts.
Scoring runs thousands of times so wants a fast model; drafting runs a few times a day so can
use a bigger one. Try models on your own articles with `score --compare`, and on a draft with **Try other models** on
any draft card on the Posts page: tick installed models and watch each one's version appear as it
finishes; **Use this one** fills the draft's box (press Save to keep it).

## Local news and trending widely

- **Local** has its own tab, kept out of *News & politics*: one board per place in
  `GOOGLE_NEWS_LOCAL` (Austin by default; comma-separate several), each Google News's local
  section for that place. It comes with `googlenews` in `TREND_SOURCES`.
- **Across platforms** shows topics that turn up on two or more boards. Items are embedded with
  a small local model (`ollama pull nomic-embed-text`), linked when alike enough
  (`CROSS_MATCH_THRESHOLD`) and your chat model names each group and drops members that are
  not really about it. Without the embedding model it matches shared words only and says so.
- A topic trending widely gets extra focus three ways: a *Trending widely* box above the
  per-platform boxes on the Articles page, a badge on matching article cards, and the full
  trend boost in an article's score (three or more boards, `WIDE_TREND_BOARDS`; two get less).
- X/Twitter is not included: its trends API is paid and scraping it is blocked.
- **Reddit was retired in December 2026.** Reddit ended its RSS feeds on 13 November 2026
  (every feed now answers 404 "Not Found"), had already sent anonymous JSON requests to its
  login page, and closed its API to new apps on 31 October 2026, with the rest of public API
  access due to end in March 2027. With no way in left that is not scraping, its boards were
  removed and the Local tab moved to Google News. The `trend_subreddits` table is dropped at
  start-up, after a backup beside the database. An old `TREND_SOURCES` that still lists
  `reddit` is fine (the name is passed over), and leftover `REDDIT_*` settings are ignored.

## Finding things

- **Search articles** on the Articles page: every word must appear in the
  title, summary or outlet; `"a phrase"` keeps words together and `-word` leaves
  one out. **News agency** filters to one outlet (type or pick one; clicking an
  outlet's name in a result does the same).
- **Search the web** (`/search`) asks Google News, then GDELT (then NewsAPI)
  for any words, over the past day, week or month. Tick the results to keep and
  they join your articles; or add the search as a standing source.
- **Delete a source** from the Sources page. A source with articles needs the
  tick that also deletes them (with their scores and ratings); posts made from
  them stay. `seed` will not put a deleted source back.
- **Make a meme / quote card**: with `DROPLET_URL` set, a draft's buttons open the
  posting app's meme maker or quote card maker in a popup with the story's words in
  it; "Add to the post" there puts the finished picture among the draft's photos
  (set `CURATOR_ORIGIN` in the posting app's `.env` to this page's address,
  `http://127.0.0.1:8001` or `http://192.168.1.208:8001`). Articles'
  own buttons just open Compose.

The same story from two sources is stored once and linked; the copy is never
scored.

## Not built yet

- **Influencer news.** Wanted, but news feeds and searches rarely cover
  influencers, so it needs a source of its own, and which one is still being
  researched. YouTube channel feeds, the YouTube Data API, and other platforms'
  own feeds are all candidates. Once a source is chosen it becomes a new source
  type, fetched like the others. The topic is only added after that; until then
  nothing could ever match it.
- **Learning from how posts did.** The numbers from each post are kept, but
  nothing uses them yet. The plan, including how to handle the many posts that
  get no engagement at all, is in [`docs/handoff-training.md`](docs/handoff-training.md).
- **Video** is a separate app, not part of the curator. Its plan is in the
  posting app's `docs/handoff-video-encoder.md`.

## Data

Everything lives in `curator/data/` by default: the database (`curator.db`,
SQLite), post photos in `media/`, and rating downloads in `ratings/`.
`CURATOR_DATA_DIR` moves the whole folder (`/data` in Docker), and
`CURATOR_DB_PATH` moves the database alone. Back the database up by copying
that file while `serve` is stopped. Rated and posted articles, and ones ticked
"Prevent prune", are never pruned: they are the training set.

## Development

```bash
python -m pytest          # curator/tests, SQLite in temp dirs; no services needed
ruff check curator pagereader
```

The original design documents are in [`docs/`](docs/); where this code
departs from them, and why, is in [`CLAUDE.md`](CLAUDE.md).

## Security

Without a password the page has no login, so it only listens on 127.0.0.1.
`serve` refuses to start with any wider `CURATOR_HOST`, or with
`CURATOR_ALLOWED_HOSTS`, until both of these are set:
`CURATOR_PASSWORD_HASH` and `CURATOR_SESSION_SECRET`. Make them with
`python -m curator hash-password`. With a password, every page and form needs
the login.
- The cookie is HttpOnly and SameSite=Lax, and Secure only over https.
- Five wrong passwords from one address in 15 minutes, or twenty in all, lock
  the login for a while.
- `CURATOR_ALLOWED_HOSTS` lists the exact `host:port` values answered besides
  localhost.

The page also refuses any other Host (DNS rebinding), and form posts from any
other site, port included: any page open in your browser could otherwise submit
to it.
