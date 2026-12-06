-- A/B tests (2026-11-27): the posting app's tests -- posts that are the same idea done differently,
-- in versions A, B... -- pulled from its /api/export/tests. The posting app makes and closes the
-- tests and works out each one's comparison; this app pools them into lessons ("photo or no photo:
-- the photo won 7 of 9"). Replaced on every pull (a test gains posts, closes, is left out), and a
-- test the posting app no longer lists is deleted here too. Verdicts are rows, not JSON.
CREATE TABLE ab_test (
  id BIGINT UNSIGNED NOT NULL PRIMARY KEY,           -- the posting app's post_tests.id
  name VARCHAR(200) NOT NULL,
  change_kind VARCHAR(30) NOT NULL,
  expectation TEXT NULL,
  status VARCHAR(20) NOT NULL,                        -- open / closed
  excluded TINYINT(1) NOT NULL DEFAULT 0,
  excluded_reason VARCHAR(300) NULL,
  source VARCHAR(20) NULL,                            -- manual / compose / curator
  verdict_note VARCHAR(300) NULL,
  created_at DATETIME NULL,
  closed_at DATETIME NULL,
  pulled_at DATETIME NOT NULL,
  KEY ix_ab_test_kind (change_kind)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- One row per version; B is the version with the thing tested, by the posting app's convention.
CREATE TABLE ab_test_variant (
  test_id BIGINT UNSIGNED NOT NULL,
  label VARCHAR(5) NOT NULL,
  description VARCHAR(300) NULL,
  waiting INT NOT NULL DEFAULT 0,                     -- posts still to go out
  PRIMARY KEY (test_id, label),
  CONSTRAINT fk_ab_variant_test FOREIGN KEY (test_id) REFERENCES ab_test (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Each version's posts by the posting app's published_posts.id, which content_item.post_ref
-- holds -- no foreign key, since a test can name a post the posting pull has not reached yet.
CREATE TABLE ab_test_member (
  test_id BIGINT UNSIGNED NOT NULL,
  label VARCHAR(5) NOT NULL,
  post_ref VARCHAR(64) NOT NULL,
  PRIMARY KEY (test_id, post_ref),
  CONSTRAINT fk_ab_member_test FOREIGN KEY (test_id) REFERENCES ab_test (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- The verdict kept when the test closed: one row per platform compared ('all' for the total across
-- platforms, given only when every version went to the same ones), and each version's numbers there.
CREATE TABLE ab_test_result (
  test_id BIGINT UNSIGNED NOT NULL,
  platform VARCHAR(50) NOT NULL,
  checkpoint SMALLINT NULL,
  per_follower TINYINT(1) NOT NULL DEFAULT 0,
  winner VARCHAR(5) NULL,                             -- a label, 'tie', or NULL for nothing to compare
  margin_pct INT NULL,
  PRIMARY KEY (test_id, platform),
  CONSTRAINT fk_ab_result_test FOREIGN KEY (test_id) REFERENCES ab_test (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE ab_test_result_variant (
  test_id BIGINT UNSIGNED NOT NULL,
  platform VARCHAR(50) NOT NULL,
  label VARCHAR(5) NOT NULL,
  interactions INT NULL,
  followers INT NULL,
  per_1k DECIMAL(12,2) NULL,
  views INT NULL,
  comments INT NULL,
  PRIMARY KEY (test_id, platform, label),
  CONSTRAINT fk_ab_rv_test FOREIGN KEY (test_id) REFERENCES ab_test (id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
