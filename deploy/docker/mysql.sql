CREATE TABLE IF NOT EXISTS originreach.presence (
    attempt_hash CHAR(64) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
    seen_at DATETIME(6) NOT NULL,
    INDEX ix_seen_at (seen_at)
) ENGINE=InnoDB;
