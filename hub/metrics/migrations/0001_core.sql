-- Core tables of the metrics database. See README for the design decisions.
-- Readings are append-only snapshots; facts that never change sit on content_item.

CREATE TABLE source (
  id SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(50) NOT NULL,
  kind VARCHAR(30) NOT NULL,
  UNIQUE KEY uq_source_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE account (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  source_id SMALLINT UNSIGNED NOT NULL,
  external_id VARCHAR(255) NOT NULL,
  handle VARCHAR(255) NULL,
  -- IANA zone in which this account's daily readings are reported
  timezone VARCHAR(64) NULL,
  UNIQUE KEY uq_account (source_id, external_id),
  CONSTRAINT fk_account_source FOREIGN KEY (source_id) REFERENCES source (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One pull or hand-off. batch_key makes a retried send idempotent.
CREATE TABLE reading_run (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  source_id SMALLINT UNSIGNED NOT NULL,
  batch_key VARCHAR(100) NULL,
  started_at DATETIME NOT NULL,
  finished_at DATETIME NULL,
  status VARCHAR(20) NOT NULL DEFAULT 'running',
  error TEXT NULL,
  UNIQUE KEY uq_run_batch (source_id, batch_key),
  CONSTRAINT fk_run_source FOREIGN KEY (source_id) REFERENCES source (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE content_item (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  account_id INT UNSIGNED NOT NULL,
  -- video, short, post, thread, article
  kind VARCHAR(20) NOT NULL,
  external_id VARCHAR(255) NOT NULL,
  title VARCHAR(500) NULL,
  url VARCHAR(500) NULL,
  published_at DATETIME NULL,
  duration_seconds INT UNSIGNED NULL,
  -- opaque id of the posting app's post; its tables are never read from here
  post_ref VARCHAR(100) NULL,
  -- deleted or private items are kept so their history survives
  availability VARCHAR(20) NOT NULL DEFAULT 'public',
  UNIQUE KEY uq_item (account_id, external_id),
  KEY ix_item_post_ref (post_ref),
  CONSTRAINT fk_item_account FOREIGN KEY (account_id) REFERENCES account (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Shared numbers for an item at one moment. Daily platform readings set
-- reading_date (as the platform reports it, in the account's timezone) and are
-- overwritten when the platform revises a recent day; point-in-time readings
-- leave it NULL and only append.
CREATE TABLE item_snapshot (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  content_item_id BIGINT UNSIGNED NOT NULL,
  reading_run_id BIGINT UNSIGNED NULL,
  taken_at DATETIME NOT NULL,
  reading_date DATE NULL,
  views BIGINT UNSIGNED NULL,
  likes BIGINT UNSIGNED NULL,
  comments BIGINT UNSIGNED NULL,
  shares BIGINT UNSIGNED NULL,
  impressions BIGINT UNSIGNED NULL,
  UNIQUE KEY uq_snapshot_day (content_item_id, reading_date),
  KEY ix_snapshot_taken (content_item_id, taken_at),
  CONSTRAINT fk_snapshot_item FOREIGN KEY (content_item_id) REFERENCES content_item (id),
  CONSTRAINT fk_snapshot_run FOREIGN KEY (reading_run_id) REFERENCES reading_run (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE youtube_item_snapshot (
  item_snapshot_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
  watch_time_minutes DECIMAL(14,2) NULL,
  average_view_duration INT UNSIGNED NULL,
  average_view_percentage DECIMAL(6,2) NULL,
  subscribers_gained INT UNSIGNED NULL,
  subscribers_lost INT UNSIGNED NULL,
  CONSTRAINT fk_yt_snapshot FOREIGN KEY (item_snapshot_id) REFERENCES item_snapshot (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Views by traffic source for one reading. referrer is the referring site for
-- external traffic and '' otherwise, so the key stays unique.
CREATE TABLE traffic_snapshot (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  item_snapshot_id BIGINT UNSIGNED NOT NULL,
  source_type VARCHAR(50) NOT NULL,
  referrer VARCHAR(255) NOT NULL DEFAULT '',
  views BIGINT UNSIGNED NULL,
  watch_time_minutes DECIMAL(14,2) NULL,
  UNIQUE KEY uq_traffic (item_snapshot_id, source_type, referrer),
  CONSTRAINT fk_traffic_snapshot FOREIGN KEY (item_snapshot_id) REFERENCES item_snapshot (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE search_term_snapshot (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  item_snapshot_id BIGINT UNSIGNED NOT NULL,
  term VARCHAR(255) NOT NULL,
  views BIGINT UNSIGNED NULL,
  UNIQUE KEY uq_term (item_snapshot_id, term),
  CONSTRAINT fk_term_snapshot FOREIGN KEY (item_snapshot_id) REFERENCES item_snapshot (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE account_snapshot (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  account_id INT UNSIGNED NOT NULL,
  reading_run_id BIGINT UNSIGNED NULL,
  taken_at DATETIME NOT NULL,
  followers BIGINT UNSIGNED NULL,
  following BIGINT UNSIGNED NULL,
  posts_count BIGINT UNSIGNED NULL,
  KEY ix_account_snapshot (account_id, taken_at),
  CONSTRAINT fk_acctsnap_account FOREIGN KEY (account_id) REFERENCES account (id),
  CONSTRAINT fk_acctsnap_run FOREIGN KEY (reading_run_id) REFERENCES reading_run (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Text of a post, description or transcript. A new row is written only when
-- the text changes, detected by body_hash (SHA-256 hex of body).
CREATE TABLE content_text (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  content_item_id BIGINT UNSIGNED NOT NULL,
  kind VARCHAR(30) NOT NULL,
  language VARCHAR(10) NULL,
  body MEDIUMTEXT NOT NULL,
  body_hash CHAR(64) NOT NULL,
  fetched_at DATETIME NOT NULL,
  UNIQUE KEY uq_text_version (content_item_id, kind, body_hash),
  CONSTRAINT fk_text_item FOREIGN KEY (content_item_id) REFERENCES content_item (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- A score for one version of a text.
CREATE TABLE sentiment (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  content_text_id BIGINT UNSIGNED NOT NULL,
  model VARCHAR(100) NOT NULL,
  label VARCHAR(50) NOT NULL,
  score DECIMAL(8,5) NULL,
  scored_at DATETIME NOT NULL,
  UNIQUE KEY uq_sentiment (content_text_id, model, label),
  CONSTRAINT fk_sentiment_text FOREIGN KEY (content_text_id) REFERENCES content_text (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
