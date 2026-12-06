-- Keys saved on the admin page, encrypted with METRICS_SECRET_KEY (Fernet), which lives only in
-- metrics.env. A key saved here is used instead of the same one in metrics.env; removing it
-- here falls back to metrics.env. fingerprint is the first 12 hex digits of the value's SHA-256
-- and length its length, so a key can be told apart from another without ever being shown.
CREATE TABLE app_secret (
  name VARCHAR(64) NOT NULL PRIMARY KEY,
  ciphertext TEXT NOT NULL,
  fingerprint CHAR(12) NOT NULL,
  length SMALLINT UNSIGNED NOT NULL,
  updated_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- "Pull now" on the admin page. The page only writes a row; the puller, which checks once a
-- minute while it waits, takes it (taken_at) and pulls that source at once.
CREATE TABLE pull_request (
  id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  source VARCHAR(20) NOT NULL,
  requested_at DATETIME NOT NULL,
  taken_at DATETIME NULL,
  KEY ix_pull_request_open (taken_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
