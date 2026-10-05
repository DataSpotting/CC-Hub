# Hand-off: learning from how posts did

A brief for whoever builds the next step of the curator's training. Written
2026-10-05. Nothing here is built yet; the data it needs is already being kept.

## What the operator asked for

Use the engagement numbers the curator now keeps to make scoring and drafting
better -- and make the training **resilient to posts that get no engagement**,
which the operator expects to be most of them.

## What exists today

- **Ratings** (`article_ratings`, append-only): interest and factuality 1-5 with a
  written reason. `scoring.rating_examples` puts recent high and low ones into the
  scoring prompt as examples. This is the strongest signal and must stay first.
- **Approved wording**: `drafting.approved_examples` puts the operator's recent
  approved posts (of the same kind: article, summary, commentary) into the drafting
  prompt.
- **Engagement numbers**: `published_posts.metrics`, filled by
  `posting.refresh_engagement` from the droplet. Per platform:
  `{"live": bool, "readings": [{"checkpoint": 1|7|15|30|0, "fetched_at", "likes",
  "reposts", "replies", "quotes", "views", "saves"}]}`. Checkpoint 0 is a manual
  refresh; 1, 7, 15 and 30 are days after posting. Kept for good.
  **Nothing reads them yet.**

What each platform reports, as the droplet reads them:

| Platform | Has views? | Notes |
|---|---|---|
| Facebook | yes (`post_media_view`) | Media views, which run lower than the old impressions |
| Instagram | yes | Also saves and reach |
| Threads | yes | Every number is an insight |
| Bluesky | no | Likes, reposts, replies, quotes only |
| Mastodon | no | Favourites, boosts, replies |

A `null` means "the platform does not report this" or "not read yet", never zero.
Keep that distinction everywhere.

## The problem with zeros

Most posts will read 0 likes, 0 reposts, 0 replies. Taken at face value, that
teaches the model "everything is bad", or teaches it whatever happened to be
posted at 3am. A zero tells you very different things depending on the case:

1. **Not read yet, or not reported** (`null`): no information. Exclude it.
2. **Barely seen** (few or no views): no information about the post itself.
   Nobody judged it. Exclude it, or give it almost no weight.
3. **Seen and ignored** (real views, no interaction): a genuine weak result.
4. **Removed** (`live: false`), or a reading missing because a checkpoint failed:
   censored, not zero. Exclude it.

The design below follows from keeping those four apart.

## Suggested design

### 1. Labels are derived, recomputable and never stored over the raw numbers

Add a table (additive, as `database._upgrade_schema` requires), e.g.
`engagement_labels`: one row per post per platform, with the checkpoint used, the
inputs, the label and a weight. A job recomputes it from `published_posts.metrics`
whenever the method changes. The raw readings stay exactly as received.

### 2. Compare like with like

Use **one checkpoint**: day 7 is a good default, since day 1 is too early and day 30
comes too late to learn from. Judge each post against **its own account on the same
platform**, over a rolling window of recent posts, not against a global number. A
Bluesky post and a Facebook post never compete with each other.

### 3. Rates where there is exposure, ranks where there is not

- **Platforms with views:** engagement rate = (likes + reposts + replies + quotes +
  saves) / views. Only label a post once its views pass a minimum (start around
  50; make it a setting). Below that it is "insufficient data".
- **Platforms without views** (Bluesky, Mastodon): there is no exposure to divide
  by, so use the post's **percentile** among the account's recent posts' totals at
  the same checkpoint. A long run of zeros then ties at the bottom, and nothing is
  concluded from it.

### 4. Shrink small numbers toward the account's normal

Use a simple empirical-Bayes / beta-binomial estimate: treat the account's typical
rate as a prior worth, say, 200 views. A post with 3 views and 1 like then sits
near the normal rate, not at a spectacular 33%. Only a post with real exposure can
move far from typical. This is the main defence against noise, and it is a few
lines of arithmetic: no new dependency.

### 5. Four labels, not a score

`outperformed` / `typical` / `underperformed` / `insufficient_data`. Set the
thresholds on the shrunk estimate relative to the account (e.g. top and bottom
20%). Give each label a weight from how much exposure backs it.
`insufficient_data` is never used for training. Expect it to be the most common
label at first, and treat that as correct, not a failure.

### 6. Keep the context with the label

Store what might explain a result, so it is not mistaken for the story's worth:
platform, kind (article / summary / commentary), topic, thread or not, photo or
not, hour and weekday posted, link placement. Later analysis can then separate
"this story did well" from "Tuesday-morning posts with photos do well".

### 7. How it feeds back in

The operator's ratings stay first. Engagement adds to them, never replaces them.

- **Scoring:** alongside `rating_examples`, add a few `outperformed` stories (and,
  only once there are enough real `underperformed` ones, a few of those), labelled
  as "the audience responded" rather than "the operator rated". Never use
  `insufficient_data`.
- **Drafting:** prefer `outperformed` approved posts when choosing
  `approved_examples` for the same kind and topic.
- **Later, fine-tuning:** an export (JSONL) of rated articles plus labelled posts,
  with the weights. A real step only once there are hundreds of labelled posts.

### 8. Show it

A small "What did well" section on the Posts page: labels per post, and how many are
`insufficient_data`, so the operator can see the method working before it changes
any prompt.

## Questions for the operator before building

- Which checkpoint should count, day 7 or day 15?
- Is a share or repost worth more than a like? (Suggest: replies and reposts 2x,
  likes 1x, saves 2x.)
- Should posts made by hand (found on the accounts, `origin = manual` on the
  droplet) count? They are not curator posts today and are not sent here.
- What minimum views before a post counts? Suggest 50, adjustable.

## How to know it works

- Unit tests with deliberately zero-heavy synthetic data:
  - 90% zeros must give mostly `insufficient_data` and no confident labels.
  - A post with 3 views and 1 like must not come out `outperformed`.
  - A clear standout with real views must.
  - Removed posts and missing readings must be excluded.
- Pin the clock with `conftest.NOW`, as every curator test does.
- Turn it on behind a setting first, and compare prompts with and without the
  engagement examples on the same articles before making it the default.
