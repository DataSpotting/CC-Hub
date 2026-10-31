-- A day's likes can be negative: YouTube reports likes net of removals, and the first real
-- pull hit -1 for a day in 2021 (a like taken back that day). Counts that come from a daily
-- report are signed. Same width, so every stored value is kept as it is.
ALTER TABLE item_snapshot
  MODIFY views BIGINT NULL,
  MODIFY likes BIGINT NULL,
  MODIFY comments BIGINT NULL,
  MODIFY shares BIGINT NULL;

ALTER TABLE youtube_item_snapshot
  MODIFY subscribers_gained INT NULL,
  MODIFY subscribers_lost INT NULL;
