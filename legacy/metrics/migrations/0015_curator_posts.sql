-- What the curator knows about a post and the posting app does not (2026-11-09): the operator's
-- rating of the story and its reasons, the outlet and its outside rating, the story's score, how
-- long after the story broke the post went out, and whether the model's draft was changed. Pulled
-- from the curator's /api/export/posts, keyed by the posting app's scheduled post id (the curator's
-- droplet_post_id), which posting_item.scheduled_post_id already holds: one row per post, however
-- many platforms it went to. Replaced on every pull: a rating can come long after the post.
INSERT INTO source (name, kind) VALUES ('curator', 'app');

CREATE TABLE curator_post (
  scheduled_post_id BIGINT UNSIGNED NOT NULL PRIMARY KEY,
  curator_post_id INT UNSIGNED NOT NULL,
  kind VARCHAR(20) NULL,
  story_topic VARCHAR(255) NULL,
  outlet VARCHAR(255) NULL,
  outlet_band VARCHAR(30) NULL,
  outlet_reliability DECIMAL(6,4) NULL,
  outlet_lean VARCHAR(60) NULL,
  outlet_lean_score DECIMAL(6,3) NULL,
  score DECIMAL(6,2) NULL,
  relevance TINYINT NULL,
  trend_boost DECIMAL(6,3) NULL,
  shelf_life VARCHAR(10) NULL,
  hours_to_post DECIMAL(10,2) NULL,
  edited TINYINT(1) NULL,
  model_version VARCHAR(100) NULL,
  rating_interest TINYINT NULL,
  rating_factuality TINYINT NULL,
  rated_at DATETIME NULL,
  updated_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The reasons ticked with the newest rating, one row each (no JSON columns here).
CREATE TABLE curator_rating_reason (
  scheduled_post_id BIGINT UNSIGNED NOT NULL,
  reason VARCHAR(100) NOT NULL,
  PRIMARY KEY (scheduled_post_id, reason),
  CONSTRAINT fk_reason_post FOREIGN KEY (scheduled_post_id) REFERENCES curator_post (scheduled_post_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The posting app now sends the outlet a curator post credits; read every post once more to fill it.
ALTER TABLE posting_item ADD COLUMN news_source VARCHAR(255) NULL;
DELETE c FROM pull_cursor c JOIN source s ON s.id = c.source_id
  WHERE s.name = 'posting' AND c.stream = 'posts';
