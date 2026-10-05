# Hand-off: the video encoder

A brief for whoever builds video posting. Written 2026-10-05, at the end of the
session that built the photo library, multiple schedules, engagement tracking
and the curator's threads. Nothing here is built yet.

## What the operator asked for

- **A third app, separate from both others.** Not part of the news curator, not
  part of this posting app. Its own repository, its own database, its own
  install.
- **It talks to this posting app to make the post.** The posting app stays the
  only thing that holds platform keys and posts -- the same rule the curator
  follows (see `CLAUDE.md`, "News curator").

## Where it runs, and why

On the operator's PC, like the curator. The droplet has 1 GB of memory and one
CPU; Whisper and FFmpeg need a GPU or a lot of patience. The PC has a 4070 Ti.
`CLAUDE.md` already says this ("Known gaps": video is unbuilt on purpose,
"Whisper and FFmpeg belong on a local machine").

So the split is:

| The encoder (PC) | This posting app (droplet) |
|---|---|
| Takes in raw video, transcribes it, lets the operator fix the words, burns captions, makes each platform's version, picks a thumbnail | Receives the finished files, holds them until the post time, sends them to each platform, reads the numbers back, deletes the files after |
| Never holds a platform key | Never runs Whisper or FFmpeg |

## Copy the curator's contract, not its code

The two apps share no code -- the encoder should install on Windows from its own
`requirements.txt` -- but the curator already solved every hard part of handing
work to the droplet. Reuse the *patterns*:

- **A token of its own.** `VIDEO_API_TOKEN`, checked like `CURATOR_API_TOKEN` in
  `app/security.py` (`hmac.compare_digest`; 503 unset, 401 wrong). Never the login
  session, and never the curator's token: each machine's token opens only its own
  routes.
- **Media goes up first, the post second.** Like `POST /api/curator/media`: one
  file per request, answered with a `media_id`, and the post names the ids. A
  retried post then names the same files instead of uploading again.
- **An idempotency key made once, reused on every retry.** Stored in
  `scheduled_posts.external_ref` (already unique), so a lost answer can simply be
  sent again.
- **The post waits on the droplet.** `scheduled_time` in UTC with an offset; the
  droplet's own one-shot scheduler sends it, so the PC can be off.
- **Validate with the real shaping.** A `validate_only` hand-off runs the same
  checks a send would (`services/post_check.py`), so a refusal names the platform.
- **Wake, wait, then submit** (`DROPLET_WAKE_SECONDS` in the curator), and send in
  the background so the encoder's page never hangs.
- **Read status and numbers back** the way `GET /api/curator/posts` does:
  per-platform outcome, permalink, every engagement reading, and `live`.

## What the droplet side needs (in this repo)

The start of it already exists from the original spec:

- `content_type = "video"` and `source = "video"` are in the ENUMs.
- A `videos` table (`app/models.py`, `Video`) with status
  `uploaded → transcribed → captioned → ready_to_post → posted`, a transcript
  column and `scheduled_posts.video_id`. Since transcription and captioning now
  happen on the PC, most of those states belong to the encoder; here a video row
  only needs "received" and "posted". Decide whether to reuse the table or replace
  it -- it holds no data yet.
- `content_builder` raises `ContentUnavailable` for video, and adapters have a
  `supports_video = False` flag.

To build:

1. `app/routes/video_api.py`: `POST /api/video/media` (upload), `POST
   /api/video/posts` (hand-off, `validate_only` too), `GET /api/video/posts`
   (status and numbers), `/reschedule`, `/cancel`. Mirror `app/routes/curator.py`.
2. **Uploads bigger than photos.** Nginx allows `client_max_body_size 32M` and the
   app `MAX_UPLOAD_MB = 25`. A minute of 1080p is easily more. Either raise both
   for the video route only (a separate Nginx `location` with its own limit, and
   repeat the four security headers there -- see the `add_header` rule in
   `CLAUDE.md`), or upload in chunks. Chunks survive a flaky connection better.
3. **Where the files live.** Instagram and Threads fetch media by URL, so the file
   they get must be under `generated/`, which is public (as photos are today);
   Facebook, Bluesky and Mastodon take the bytes. Keep the upload private and make
   the public copy only at send time, then delete both after posting -- the same
   one-minute delay photos use (`POST_MEDIA_DELETE_DELAY_SECONDS`). Watch the disk:
   the droplet has little, and a failed post keeps its files for a retry.
4. **A video send per adapter**, behind `supports_video`:
   - Facebook: upload to the Page's `/videos`.
   - Instagram: a `REELS` container with `video_url`, polled until finished, then
     published (like the photo carousel, but slower -- poll for minutes).
   - Threads: a `VIDEO` container with `video_url`, polled, then published.
   - Bluesky: video goes through Bluesky's video service, which processes it before
     the post can embed it.
   - Mastodon: the v2 media upload is asynchronous; poll the attachment until it is
     processed.
   - Reddit: video posting is awkward; leave it out at first.
   Every one of these has length, size and format limits that change often. Look
   them up from each platform's current documentation when building, and keep
   them as constants on the adapter, the way `max_images` and `max_text_length`
   are.
5. **Results and numbers.** A video post gets `published_posts` rows and
   engagement readings like any other; views matter most here.

## What the encoder app does (its own repo)

A suggested shape, for the operator to confirm:

1. **Ingest:** drop in a video. Keep the original.
2. **Transcribe** with Whisper (faster-whisper on the GPU), with word timings.
3. **Edit the words:** a page showing the transcript; the operator fixes names and
   mistakes. Their corrections are worth keeping, like the curator keeps the
   operator's approved wording.
4. **Captions:** burn them in with FFmpeg (styled subtitles), in a style the
   operator picks once.
5. **One version per shape:** 9:16 for Reels, Threads and Bluesky, plus whatever
   else the chosen platforms want. H.264 video, AAC audio, MP4 with the index at the
   front ("faststart"), loudness evened out, sized under each platform's limit.
6. **Thumbnail / cover** chosen from a frame.
7. **Post text** per post, with hashtags as the posting app already fits them.
8. **Hand off** to the droplet as above, then show each platform's outcome and the
   numbers that come back.

## Questions for the operator before building

- Which platforms, and in what order? (Instagram Reels and Facebook are the
  likeliest first pair.)
- How long are the videos usually? This decides upload chunking and size limits.
- Vertical only, or also square and landscape?
- Caption style: one look for everything, or per video?
- Should the original files be kept on the PC after posting, and for how long?
- Is YouTube or TikTok wanted later? Neither is in the posting app; each would be a
  new adapter there, not in the encoder.

## How to know it works

- Tests on both sides with fakes, like everything else here: `httpx.MockTransport`
  for the platforms, a fake droplet for the encoder (the curator's
  `curator/tests/fakes.py` is the model).
- Then one real post per platform, on the operator's accounts, checked by hand.
  Nothing Meta or Bluesky-related could be reached from the environment this was
  written in, so the first real run is the real test.
