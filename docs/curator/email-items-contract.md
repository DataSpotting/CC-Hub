# Email items: contract between the PC digest tool and the curator

Status: **curator side built (2026-11-16), tested against fakes only. The PC side and the home-network step are not done.** Settings: `EMAIL_FEED_URL`, `EMAIL_FEED_TOKEN`, `EMAIL_MAX_PAGES`; `python -m curator email [--dry-run|--reset-cursor]`.
Scope: newsletter issues (Substack, 404 Media, The New Republic and the like) summarised on the
operator's PC appear in this app, in an **Email view** and in "For you", and the operator's ratings
teach "For you". It is a new source type in this app, not a second app.

## 1. Rules this follows

- The curator **pulls**; the PC pushes nothing. Same shape as the metrics app pulling `/api/export/*`
  (own bearer token, never the login, never `CURATOR_API_TOKEN`).
- Only **derived** items leave the PC. The mailbox login, Graph tokens and full email text stay there.
- Email items are **never postable**, by code, not by convention (section 9).
- Schema changes are additive and nullable (`database._upgrade_schema`). Nothing existing changes shape.
- The default Articles list is unchanged: email items are excluded from it and from its counts.
- Email text is untrusted. It is rendered only through Jinja autoescaping or `textContent`, and never
  put into a model prompt as an instruction (it may be shown to the scorer as data, see section 8).

## 2. Record shape (one JSON object per issue)

The PC tool's `items.jsonl` field names are not confirmed (the sample file is pending). The names below
are the contract; the PC side maps its own names onto them. Fields marked *new* are not captured today.

| Field | Type | Required | Notes |
|---|---|---|---|
| `id` | string | yes | Stable, unique, never reused: Graph `immutableId` of the message (*new*; request `Prefer: IdType="ImmutableId"`). Idempotency key; becomes `articles.item_ref`. |
| `seq` | integer | yes | Strictly increasing per record on the PC (append order). The cursor, section 4. |
| `title` | string | yes | Issue subject. Max 500 chars (the column). |
| `sender` | string | yes | Display name, e.g. "404 Media". Becomes the source (section 6). |
| `received_at` | string | yes | UTC, explicit `+00:00`. Becomes `published_at`. |
| `link` | string or null | yes | http(s) only. Section 5. Null is allowed. |
| `summary` | string | yes | 4 to 6 sentences. Becomes `articles.summary`. |
| `key_points` | list of strings | no | Up to 3. Stored in a new nullable JSON column. |
| `topics` | list of strings | yes | Names from the PC's fixed list, section 7. |
| `primary_topic` | string | yes | One of `topics`. |
| `read_priority` | integer 1-5 | no | Kept for display. **Never** used as a rating or a weight. |
| `reason` | string | no | One line from the PC critic pass. Display only. |
| `suspected_injection` | boolean | no | The PC's flag. If true the item is stored but kept out of any model prompt. |

Not in a record, by design: the email body, recipients, message headers, any Graph id other than `id`.
Unknown extra fields are ignored; a record missing a required field is skipped and counted (section 6).

## 3. How the curator pulls

A new `Source.source_type = "email"` with `config = {"url": "<base>", "token_env": ...}` is **not**
used: the base URL and token are settings, not rows (`EMAIL_FEED_URL`, `EMAIL_FEED_TOKEN`), because a
token in the `sources` table would show on the Sources page. Blank `EMAIL_FEED_URL` turns the whole
feature off, which is today's behaviour.

One source row per sender is created on first sight (like `ingest.publisher_source`), so each
newsletter can be listed, switched off, and (later) given a hand rating. The collector itself is one
fetch per cycle for the feed, not one per sender; it runs in the existing collect stage
(`collection.collect_articles`) behind its own try/except, so a dead feed fails alone and shows in the
Email page and the CLI report.

### Endpoints (served by the PC, read-only)

- `GET /ping` returns `{"ok": true, "latest_seq": N}`.
- `GET /items?after=<seq>&limit=<n>` returns `{"items": [...], "next_after": <seq>, "more": bool}`.
  `limit` default 50, max 200. Items are in `seq` order. Only `GET` is served.

### Auth

`Authorization: Bearer <EMAIL_FEED_TOKEN>`, compared with `hmac.compare_digest`. 401 for a wrong or
missing token. Its own secret, never reused for the login, `CURATOR_API_TOKEN` or `METRICS_API_TOKEN`
(`serve` refuses to start with it equal to either). It lives in `~/secrets` on the PC and in the
curator's environment, never in chat or the repo.

### Cursor

The curator stores the highest `seq` it has **committed** in `app_state` (`email_after`). It sends it
as `after`, and advances it only after the page's articles are committed. A crash mid-page re-reads
the page; duplicates are harmless because `store_articles` skips an existing `url_hash` and the item
is also matched on `item_ref`. The cursor never moves backwards; if the PC's `latest_seq` is *lower*
than the stored cursor (the PC's file was deleted or rebuilt), the curator does not reset silently:
it records "feed restarted; cursor kept" in the recorded status and the operator decides (a CLI flag
`email --reset-cursor`).

### Error handling

| Situation | Behaviour |
|---|---|
| PC off, asleep, firewall drops packets | Connect timeout 10 s (as `OLLAMA_CONNECT_SECONDS`). The reason is recorded (`app_state` `email_feed`, shown on the Email page and by `python -m curator email`); cursor unchanged; next cycle retries. Nothing is lost: records wait in `items.jsonl` on the PC's disk. |
| 401 / 503 | the status says token wrong or feed disabled. No retry within the run. |
| 5xx or timeout mid-page | Keep what was committed, stop, retry next cycle. |
| One record invalid | Skip it, count it in the run report and the status ("2 skipped"), advance past it. |
| Page larger than expected | Pull at most `EMAIL_MAX_PAGES` (default 10) pages per run; the rest next run. |
| Non-JSON or oversized body | Treated as a failed fetch. Bodies over 2 MB are refused. |

**When it pulls.** With `EMAIL_PULL_TIMES` blank, with every 4-hour collection. With it set
(for example `07:00, 07:30, 20:30, 21:00`, in `APP_TIMEZONE`), the scheduled cycle leaves email out and the
scheduler pulls at exactly those times. A second time per run covers a slow digest run; a repeat stores
nothing twice. "Collect", "Run everything now" and `python -m curator email` are deliberate and always pull.
The PC's feed need only be up after its 06:30 and 20:00 digest runs: it is started at the end of
`run_digests.sh` and left up for about an hour. A pull while it is down fails quietly and waits.
The 07:00 to 12:00 Ollama window does not matter: pulling email calls no model. Embedding does (section 8)
and follows the same window rule as "For you".

## 4. Where the PC serves from (needs the operator's OK before anything is touched)

Two options. **Neither is done.** Both touch the home network, so each step is asked first.

- **A. A small read-only server on the PC** (the agent-sandbox in WSL). Needs the Windows firewall rule and
  WSL port forwarding or mirrored networking for `192.168.1.77:<port>`. Current steps must be looked up for the
  operator's WSL version; do not guess. Bind to the LAN address only, one token, read-only, no directory
  listing, rate limit.
- **B. A file the server already reads.** The PC tool copies a trimmed `items-feed.jsonl` to a share the
  home server can read (nothing listens on the PC). The curator reads the file with the same `after` logic.
  Simpler and safer, but depends on a share existing and being mounted into the container.

Recommendation: decide after the contract is agreed. The curator-side parsing is the same for both; only
the fetch function differs.

## 5. Which URL becomes the article URL

Requirements from the curator: a unique http(s) address (`url_hash` is unique and the page renders it as
an `href`). Posting must never use it.

- **Preferred: Graph `message.webLink`.** Microsoft describes it as the URL for opening the message in
  Outlook on the web. It opens only for someone signed in to the mailbox, which is right for paywalled mail.
- **Known caveats** (community reports, not confirmed against the operator's tenant, and the docs page
  could not be fetched from the session that wrote this): the link embeds the message id, so if the message is
  moved to another folder the id changes and the link can break; it fails for delegates and shared mailboxes.
  The operator's rules move mail into Newsletters, so the PC must read `webLink` **after** the move, from the
  folder it reads (it already reads by folder), and treat it as display only.
- **Dedup key is `id` (immutableId), not the link.** The link may change; `id` does not. The curator stores
  `item_ref = id` (unique when present) and builds the stored `url` from `link`, falling back to a stable
  synthetic URL `https://email.invalid/<source-slug>/<id>` when `link` is null. `.invalid` is reserved and
  never resolves. The page shows no clickable link for a synthetic address (`url` host `email.invalid`).
- **Verify on real mail before step 6**: one Newsletters item and one moved item, open the stored `webLink`
  signed in. Any failure means: use the sender's own public web version if the issue has one, else no link.

## 6. How records become articles and sources

- Source: name = `sender`, `source_type = "email"`, credibility default 0.5, `outlet_rating_id` NULL.
  No outlet rating is looked up for email sources (`ratings.match` only runs for `OUTLET_SOURCE_TYPES`, which
  stays `("rss", "publisher")`).
- Article: `title`, `url`, `url_hash` (of the stored url), `title_hash`, `summary`, `published_at`,
  `fetched_at` = pull time, `topic_id` from section 7. New nullable columns: `item_ref` (String, indexed, not
  unique-constrained by the upgrader: it cannot add unique columns; uniqueness is checked in code and by
  `url_hash`), `key_points` (JSON), `email_meta` (JSON: `reason`, `read_priority`, raw `topics`).
- `content` stays NULL (no email body ever arrives).
- Run report counts: stored, already seen, skipped (invalid), exactly as `CollectionReport` does today.

## 7. Topic mapping

The PC chooses only from a fixed list. The curator maps by case-insensitive exact name:

| PC topic | Curator topic |
|---|---|
| Business, Entertainment, Environment, Federal Reserve Policy, Gaming, Geopolitics, National Politics, Science and Technology, State Politics, Texas News, Weird News | same name |
| a PC topic the curator lacks | the curator topic named for it in `EMAIL_TOPIC_MAP` (`Their Name=Our Topic, ...`, blank by default), else no topic |
| anything else or "Other" | no topic |

`primary_topic` sets `topic_id` by exact name; the other topics stay in `email_meta`. Mapping never invents or guesses a topic; the PC's own label stays in `email_meta`. Adding
the three as real topics later is one `seed` change (needs descriptions, keywords, hashtags); until then
nothing is lost because the raw label is stored. **Decided (2026-11-16):** the operator is refining the topic list, so nothing is added to it now; the optional `EMAIL_TOPIC_MAP` setting stands in meanwhile.

## 8. Embedding, scoring and "For you"

- **Embedding.** Web articles embed the title only (`Article.title_embedding`). For email, title alone is
  often vague, so the embed text is `title + " " + summary`, stored in the same column, only for
  `source_type = "email"`. `stories` leaves email out of folding altogether; `foryou` embeds email rows from `title + summary`. The
  similarity maths in `foryou` is unchanged. Web and email vectors share one space (same model), so a liked
  newsletter lifts similar web stories and the reverse.
- **For you.** The pool is "this week's originals not rated or posted" and `_rated` takes any rated article, so
  email items need no change to qualify. Ratings the operator gives email items count exactly like any other
  (interest 1-5, reasons, newest rating counts, 180-day half-life). **No hand weights**: `read_priority` and
  `reason` are shown, not used. The page shows an "Email" chip and the sender.
- **Scoring (the 0-100 score).** Not applied. `scoring._eligible` requires an outlet reliability rating, email
  sources have none, so email items are never scored and never auto-drafted. This is by design: 40 of the 100
  points are an outside reliability rating that does not exist for a newsletter. If the operator later wants a
  score, he sets a manual rating on the Ratings page and the existing rule applies unchanged.
- **Folding and prune.** `stories.py` must **exclude** email from folding (an email must not become the copy or
  leader of a web story). `housekeeping.prune` treats email like an ordinary article (`PRUNE_AFTER_DAYS`); rated
  ones are never pruned, as today. The 72-hour title-hash duplicate check is skipped for email (a newsletter
  re-sent with the same title is still a distinct message by `id`).
- **Prompt safety.** Summaries are model output derived from untrusted mail. If anything ever puts an email
  summary into a model prompt (it does not today), it goes in as quoted data, and an item with
  `suspected_injection` is left out.

## 9. Email items can never be posted

Defence in depth, because today any article can be drafted (`POST /articles/{id}/draft`):

1. `draft_article` (web.py) refuses an email article for every `kind` (article, summary, commentary).
   `summary` would copy paywalled text; `commentary` still attaches the article.
2. `drafting.draft_for_article`, `drafting.blank_post` and `drafting.prepare_draft` raise a clear error for an
   email article, so the scheduled draft stage and "Try a model" cannot reach it either.
3. `posting.check_ready_to_send` and the approve path refuse a post whose article is email, in case one existed.
4. The templates hide every Draft/commentary button on an email row and say why ("Email items are private").
5. The hand-off never carries an email `url` (`post_link` refuses it).
6. Tests: each of the above, plus "a post made before the guard cannot be sent".

## 10. Email view

A fourth view beside the existing ones, reached from the Articles page's navigation: `/?feed=email`, listing email articles newest first with sender, topic, summary, key points, priority and reason,
the rating form, and the open-in-Outlook link when real. The default Articles list and its counts exclude
`source_type = "email"`; the exclusion lives in one helper used by every list query. "For you" includes email
items with a chip. Nothing in the current feed is edited.

## 11. Security and privacy

- Token is its own secret; the endpoint is read-only; the fetcher never follows redirects to another host.
- The record has no mail body or headers. Summaries and key points are stored in the private database only; they
  never go to the posting app, the metrics export, or `/api/export/*` (the export lists only posted stories,
  so email is excluded already: no post can exist for an email item).
- Paywalled content stays private to this database. The Email view sits behind the same login as every page.

## 12. Plan, in small steps

0. **Operator decisions** (answered or open): Email view, own place (answered); the extra topics (decided: later, via `EMAIL_TOPIC_MAP` meanwhile); PC option A or B (open, home network, ask first).
1. This document reviewed and agreed. Nothing else changes.
2. **PC side** (a Claude Code session in `~/workspace/briefing`, fake data only): add `id`, `seq`, `link` and the
   other fields above to `items.jsonl`; a read-only feed (option A or B). Contract-tested against a fake file.
3. **Curator, schema + collector:** `email` source type, three nullable columns, `EMAIL_FEED_*` settings,
   `email_feed.py` (fetch, cursor, errors), wired into `collect_articles`. Fakes only (`httpx.MockTransport`).
4. **Curator, the unpostable guard:** section 9, with tests. Done before any email row can exist in the real
   database.
5. **Curator, view and embedding:** the Email view, the list exclusion helper, title+summary embedding, folding
   exclusion, topic mapping.
6. **Operator runs it on real data:** verify `webLink` (section 5), open the home-network step (asked first),
   pull, rate a few email items, check "For you" and `foryou --report`.

Each step is its own change, tested with `pytest` and `ruff`, and reviewed before the next.

## 13. Open questions for the operator

1. ~~Extra topics~~ Decided: not now; map with `EMAIL_TOPIC_MAP` if wanted.
2. PC serves a small read-only server (A) or drops a file the server can read (B)?
3. Is the Graph `webLink` acceptable as display-only, with the synthetic address as the fallback?
4. Should an email source ever be allowed a hand rating (turning scoring on for it), or stay unscored?
