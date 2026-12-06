-- More of each posting-app post, for the analysis pages that move here from the posting app:
-- what kind of post it was, its Threads topic, the quote's subject, how many photos, and the
-- posting app's scheduled post id (the curator knows posts by that id). One row per post, a
-- typed extension of content_item like youtube_item_snapshot is of item_snapshot. Facebook's and
-- Instagram's reach goes on the reading itself (NULL where a platform does not report it).
CREATE TABLE posting_item (
  content_item_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
  content_type VARCHAR(30) NULL,
  kind_key VARCHAR(30) NULL,
  kind_label VARCHAR(60) NULL,
  topic VARCHAR(100) NULL,
  author_field VARCHAR(40) NULL,
  image_count SMALLINT UNSIGNED NULL,
  scheduled_post_id BIGINT UNSIGNED NULL,
  KEY ix_posting_item_scheduled (scheduled_post_id),
  CONSTRAINT fk_posting_item FOREIGN KEY (content_item_id) REFERENCES content_item (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

ALTER TABLE item_snapshot ADD COLUMN reach BIGINT UNSIGNED NULL AFTER impressions;

-- Read every post and reading once more so the new columns are filled for the old ones too.
-- Both are upserts, so the second read adds nothing twice. (`pull posting --reread` does the
-- same by hand, e.g. if the posting app started sending reach after this ran.)
DELETE c FROM pull_cursor c JOIN source s ON s.id = c.source_id
  WHERE s.name = 'posting' AND c.stream IN ('posts', 'engagement');
