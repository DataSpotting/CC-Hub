-- Audience retention for one video as of one reading: 100 points, how far through
-- the video (0.01 .. 1.00) and how much of the audience was still watching. The
-- watch ratio can exceed 1 (a Short that is replayed). Hangs off the video's
-- lifetime (cumulative) snapshot for the day it was read.
CREATE TABLE youtube_retention_point (
  item_snapshot_id BIGINT UNSIGNED NOT NULL,
  elapsed_ratio DECIMAL(4,2) NOT NULL,
  audience_watch_ratio DECIMAL(9,5) NULL,
  relative_retention_performance DECIMAL(9,5) NULL,
  PRIMARY KEY (item_snapshot_id, elapsed_ratio),
  CONSTRAINT fk_yt_retention FOREIGN KEY (item_snapshot_id) REFERENCES item_snapshot (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
