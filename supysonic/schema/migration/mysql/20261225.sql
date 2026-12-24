CREATE TABLE IF NOT EXISTS artist_chart (
    artist_id CHAR(32) PRIMARY KEY,
    artist_name VARCHAR(256) NOT NULL,
    track_count INTEGER NOT NULL DEFAULT 0,
    payload MEDIUMTEXT NOT NULL,
    next_refresh BIGINT NOT NULL DEFAULT 0,
    lease_until BIGINT NOT NULL DEFAULT 0,
    FOREIGN KEY (artist_id) REFERENCES artist(id) ON DELETE CASCADE
) DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
