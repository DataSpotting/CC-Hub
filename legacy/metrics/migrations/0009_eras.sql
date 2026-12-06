-- Eras and breaks in the channel's life, set on the dashboard's Eras page (never hard-coded).
-- An era is a named stretch ("Launch", "Dormant", "Revival"); a break is a gap when the channel
-- was quiet. They are labels laid over the readings when a page is drawn: no reading points at
-- one, so changing or deleting an era changes no data. end_date NULL means still going. Days are
-- the same days as item_snapshot.reading_date. Eras may not overlap eras, nor breaks breaks
-- (cypher_metrics/eras.py); a break may fall inside an era.
CREATE TABLE era (
  id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
  kind VARCHAR(10) NOT NULL,
  name VARCHAR(100) NOT NULL,
  start_date DATE NOT NULL,
  end_date DATE NULL,
  note VARCHAR(500) NULL,
  updated_at DATETIME NOT NULL,
  KEY ix_era_start (start_date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
