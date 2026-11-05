-- More of each posting-app post, for the Posts page's analysis (2026-11-05):
-- the quote's author, the card's design (preset = shape, theme = its two colours, layout =
-- where the photo sits), and the links: how many, and where the first went on that platform
-- (post / comment / card / inline / thread_last; NULL with no link, or for a post sent before
-- the posting app recorded it -- its count is then worked out there from the post's options or
-- its text).
ALTER TABLE posting_item
  ADD COLUMN author_name VARCHAR(200) NULL,
  ADD COLUMN card_preset VARCHAR(20) NULL,
  ADD COLUMN card_theme VARCHAR(20) NULL,
  ADD COLUMN card_layout VARCHAR(30) NULL,
  ADD COLUMN link_count SMALLINT UNSIGNED NULL,
  ADD COLUMN link_placement VARCHAR(20) NULL;

-- A thread's reading holds the whole thread's numbers; these are its opening post's own
-- (the posting app's reading `head`), NULL for an ordinary post.
ALTER TABLE item_snapshot
  ADD COLUMN head_likes BIGINT NULL,
  ADD COLUMN head_reposts BIGINT NULL,
  ADD COLUMN head_comments BIGINT NULL,
  ADD COLUMN head_quotes BIGINT NULL,
  ADD COLUMN head_saves BIGINT NULL;

-- Read every post and reading once more so the new columns are filled for the old ones too
-- (both are upserts; a repeat read fills only the columns that were missing).
DELETE c FROM pull_cursor c JOIN source s ON s.id = c.source_id
  WHERE s.name = 'posting' AND c.stream IN ('posts', 'engagement');
