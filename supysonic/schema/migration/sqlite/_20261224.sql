CREATE TABLE album_discovery_order_new (
    id CHAR(36) PRIMARY KEY,
    library_key VARCHAR(128) NOT NULL,
    storefront VARCHAR(2) NOT NULL,
    album_id VARCHAR(64) NOT NULL,
    quota_date DATE NOT NULL,
    status VARCHAR(16) NOT NULL CHECK (status IN ('reserved', 'submitted', 'associated')),
    oracle_task_id VARCHAR(128),
    created_at DATETIME NOT NULL,
    UNIQUE(library_key, storefront, album_id)
);
INSERT INTO album_discovery_order_new
    (id, library_key, storefront, album_id, quota_date, status, oracle_task_id, created_at)
SELECT id, library_key, storefront, album_id, quota_date, status, oracle_task_id, created_at
FROM album_discovery_order;
DROP TABLE album_discovery_order;
ALTER TABLE album_discovery_order_new RENAME TO album_discovery_order;
CREATE INDEX idx_album_discovery_order_quota ON album_discovery_order (library_key, quota_date, status);

CREATE TABLE album_discovery_preview_new (
    id CHAR(36) PRIMARY KEY,
    user_id CHAR(36) NOT NULL,
    library_key VARCHAR(128) NOT NULL,
    storefront VARCHAR(2) NOT NULL DEFAULT 'cn',
    day DATE NOT NULL,
    payload TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    UNIQUE(user_id, library_key, storefront, day),
    FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
);
INSERT INTO album_discovery_preview_new (id, user_id, library_key, day, payload, created_at)
SELECT id, user_id, library_key, day, payload, created_at FROM album_discovery_preview;
DROP TABLE album_discovery_preview;
ALTER TABLE album_discovery_preview_new RENAME TO album_discovery_preview;

CREATE TABLE album_discovery_release_new (
    id CHAR(36) PRIMARY KEY,
    library_key VARCHAR(128) NOT NULL,
    storefront VARCHAR(2) NOT NULL DEFAULT 'cn',
    album_id VARCHAR(64) NOT NULL,
    album_url TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    expected_tracks TEXT NOT NULL,
    reconciliation TEXT NOT NULL,
    ready_at DATETIME,
    checked_at DATETIME,
    oracle_status VARCHAR(32) NOT NULL,
    oracle_day DATE,
    oracle_detail TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    UNIQUE(library_key, storefront, album_id)
);
INSERT INTO album_discovery_release_new
    (id, library_key, album_id, album_url, title, artist, expected_tracks, reconciliation,
     ready_at, checked_at, oracle_status, oracle_day, oracle_detail, created_at)
SELECT id, library_key, album_id, album_url, title, artist, expected_tracks, reconciliation,
       ready_at, checked_at, oracle_status, oracle_day, oracle_detail, created_at
FROM album_discovery_release;
DROP TABLE album_discovery_release;
ALTER TABLE album_discovery_release_new RENAME TO album_discovery_release;
