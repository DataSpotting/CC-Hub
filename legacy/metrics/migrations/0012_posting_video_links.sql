-- Which YouTube videos a posting-app post linked to (2026-11-05), so a video's page can say where
-- and when it was shared. Found by the puller in the post's link addresses (the posting app's
-- `link_urls`: its links wherever they went, and any URL in its text). `video_id` is YouTube's id,
-- matched to the video's content_item when the page is drawn, so a share pulled before its video
-- still counts once the video arrives.
CREATE TABLE posting_video_link (
  content_item_id BIGINT UNSIGNED NOT NULL,
  video_id VARCHAR(20) NOT NULL,
  PRIMARY KEY (content_item_id, video_id),
  KEY ix_posting_video_link_video (video_id),
  CONSTRAINT fk_posting_video_link FOREIGN KEY (content_item_id) REFERENCES content_item (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Read every post once more so the links of the ones already here are found.
DELETE c FROM pull_cursor c JOIN source s ON s.id = c.source_id
  WHERE s.name = 'posting' AND c.stream = 'posts';
