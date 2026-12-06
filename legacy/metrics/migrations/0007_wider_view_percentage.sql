-- A day's average view percentage can pass 100 by a long way: a short Short that one viewer
-- loops is watched many times over. The real channel sent a day at or above 10,000% (video
-- xTFr6KH39G8, 2026-07-07), which DECIMAL(6,2) refused (MySQL 1264). Widened, same scale, so
-- every stored value is kept as it is.
ALTER TABLE youtube_item_snapshot
  MODIFY average_view_percentage DECIMAL(10,2) NULL;
