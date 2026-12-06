-- Comments and replies (2026-11-09): under the posting app's posts (its /api/export/comments) and
-- under the channel's videos (YouTube's commentThreads). One table for both: the analysis is the
-- same. Upserted by item and the platform's own id, so a re-read updates likes and edited text.
-- is_owner is the account itself answering: kept, never counted as what others said.
CREATE TABLE content_comment (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  content_item_id BIGINT UNSIGNED NOT NULL,
  external_id VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  parent_external_id VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL,
  author_handle VARCHAR(255) NULL,
  author_name VARCHAR(255) NULL,
  body MEDIUMTEXT NULL,
  published_at DATETIME NULL,
  likes INT NULL,
  is_owner TINYINT(1) NOT NULL DEFAULT 0,
  fetched_at DATETIME NOT NULL,
  UNIQUE KEY uq_comment (content_item_id, external_id),
  KEY ix_comment_published (published_at),
  CONSTRAINT fk_comment_item FOREIGN KEY (content_item_id) REFERENCES content_item (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
