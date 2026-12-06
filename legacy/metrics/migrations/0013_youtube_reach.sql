-- Thumbnail impressions and click-through rate (2026-11-09), from the YouTube Reporting API's
-- reach report: the Analytics API does not have them. Impressions go in item_snapshot.impressions
-- on the video's daily row (a column there since 0001, unused until now); the rate is YouTube's,
-- so it sits beside the other YouTube-only numbers. A share, 0..1 (clicks over impressions).
ALTER TABLE youtube_item_snapshot ADD COLUMN impressions_ctr DECIMAL(9,6) NULL;

-- The Reporting API writes a report daily for a job, created once and remembered here.
CREATE TABLE youtube_report_job (
  report_type_id VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
  job_id VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  created_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Each report file imported, so none is read twice. Google can write a day again under a new id;
-- files are imported oldest first, so the newest version of a day is the one kept.
CREATE TABLE youtube_report_file (
  report_id VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
  job_id VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  start_time DATETIME NULL,
  create_time DATETIME NULL,
  imported_at DATETIME NOT NULL,
  rows_stored INT UNSIGNED NOT NULL DEFAULT 0,
  KEY ix_report_file_job (job_id, create_time)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
