-- The posting app is a source of readings in its own right (reading_run needs
-- one), and each pulled stream remembers how far it has read.
INSERT INTO source (name, kind) VALUES ('posting', 'app');

CREATE TABLE pull_cursor (
  source_id SMALLINT UNSIGNED NOT NULL,
  stream VARCHAR(30) NOT NULL,
  after_id BIGINT UNSIGNED NOT NULL DEFAULT 0,
  updated_at DATETIME NOT NULL,
  PRIMARY KEY (source_id, stream),
  CONSTRAINT fk_cursor_source FOREIGN KEY (source_id) REFERENCES source (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
