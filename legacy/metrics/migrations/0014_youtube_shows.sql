-- Shows (2026-11-09): which of the channel's shows a video belongs to, set by the operator on the
-- Shows page and applied when a page is drawn, like eras: no reading refers to a show. A video is
-- in a show when its description carries the show's hashtag, or else when it sits in a playlist
-- marked as the show's. Seeded with the four shows on the website's About page, with no hashtag or
-- playlist yet: a channel-wide tag would otherwise put every video in one show.
CREATE TABLE youtube_show (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(100) NOT NULL,
  hashtag VARCHAR(100) NULL,
  updated_at DATETIME NOT NULL,
  UNIQUE KEY uq_show_name (name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT INTO youtube_show (name, updated_at) VALUES
  ('Cypher Report', UTC_TIMESTAMP()), ('Cypher State', UTC_TIMESTAMP()),
  ('Cypher Clash', UTC_TIMESTAMP()), ('Praxis Run', UTC_TIMESTAMP());

-- The channel's own playlists, read every pull. show_id is the operator's choice; a playlist that
-- disappears from the channel is deleted with its membership.
CREATE TABLE youtube_playlist (
  id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL PRIMARY KEY,
  account_id INT UNSIGNED NOT NULL,
  title VARCHAR(255) NULL,
  item_count INT UNSIGNED NULL,
  show_id INT UNSIGNED NULL,
  updated_at DATETIME NOT NULL,
  CONSTRAINT fk_playlist_account FOREIGN KEY (account_id) REFERENCES account (id),
  CONSTRAINT fk_playlist_show FOREIGN KEY (show_id) REFERENCES youtube_show (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE youtube_playlist_item (
  playlist_id VARCHAR(64) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL,
  content_item_id BIGINT UNSIGNED NOT NULL,
  PRIMARY KEY (playlist_id, content_item_id),
  KEY ix_playlist_item_video (content_item_id),
  CONSTRAINT fk_playlist_item_playlist FOREIGN KEY (playlist_id) REFERENCES youtube_playlist (id) ON DELETE CASCADE,
  CONSTRAINT fk_playlist_item_video FOREIGN KEY (content_item_id) REFERENCES content_item (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
