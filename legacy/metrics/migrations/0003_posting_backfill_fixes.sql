-- Review fixes found while checking the schema against the posting app's data.
-- A new file rather than an edit to 0001, which may already be applied.

-- Ids from the platforms are case-sensitive (YouTube video ids), but the default
-- collation is not: 'aBc' and 'abc' collided on uq_item. Widths match the
-- posting app's published_posts.external_id (500) and permalink (1000).
ALTER TABLE account
  MODIFY external_id VARCHAR(500) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL;

ALTER TABLE content_item
  MODIFY external_id VARCHAR(500) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  MODIFY url VARCHAR(1000) NULL,
  ADD COLUMN origin VARCHAR(20) NOT NULL DEFAULT 'system' AFTER availability;

ALTER TABLE reading_run
  MODIFY batch_key VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL;

ALTER TABLE content_text
  MODIFY body_hash CHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL;

-- basis says what the numbers mean: 'daily' rows (reading_date set) are that
-- day's increment, 'cumulative' rows are a running total at taken_at. Summing
-- across the two would be wrong, so every writer has to choose.
-- source_ref names the row in the app it came from (for example
-- 'posting:engagement:123'); its unique key makes a repeated pull or backfill a
-- no-op, which a NULL reading_date cannot do on its own.
-- checkpoint is the posting app's 1/7/15/30 (0 = refresh); it cannot be worked
-- out from taken_at because a late reading takes the latest due checkpoint.
-- thread_* and own_replies: a thread's numbers are summed over its posts, and
-- the author's own follow-ups are taken out of replies.
ALTER TABLE item_snapshot
  ADD COLUMN basis VARCHAR(10) NOT NULL AFTER reading_date,
  ADD COLUMN checkpoint SMALLINT NULL AFTER basis,
  ADD COLUMN source_ref VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL AFTER checkpoint,
  ADD COLUMN reposts BIGINT UNSIGNED NULL AFTER shares,
  ADD COLUMN quotes BIGINT UNSIGNED NULL AFTER reposts,
  ADD COLUMN saves BIGINT UNSIGNED NULL AFTER quotes,
  ADD COLUMN thread_posts SMALLINT UNSIGNED NULL,
  ADD COLUMN thread_read SMALLINT UNSIGNED NULL,
  ADD COLUMN own_replies INT UNSIGNED NULL,
  ADD UNIQUE KEY uq_snapshot_source_ref (source_ref);

-- One follower reading per account per day, so re-reading a day replaces it.
ALTER TABLE account_snapshot
  ADD COLUMN reading_date DATE NULL AFTER taken_at,
  ADD UNIQUE KEY uq_account_day (account_id, reading_date);
