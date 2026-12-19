CREATE TABLE placement_20261219 (
    id CHAR(36) PRIMARY KEY,
    selection_id CHAR(36) NOT NULL UNIQUE,
    user_id CHAR(36) NOT NULL,
    playlist_id CHAR(36) NOT NULL,
    day DATE NOT NULL,
    track_id CHAR(36) NOT NULL,
    position INTEGER NOT NULL,
    created_at DATETIME NOT NULL,
    UNIQUE(user_id, day, position),
    FOREIGN KEY (selection_id) REFERENCES album_discovery_selection(id) ON DELETE CASCADE,
    FOREIGN KEY (user_id) REFERENCES user(id) ON DELETE CASCADE
);
INSERT INTO placement_20261219
    SELECT id, selection_id, user_id, playlist_id, day, track_id, position, created_at
    FROM album_discovery_placement;
DROP TABLE album_discovery_placement;
ALTER TABLE placement_20261219 RENAME TO album_discovery_placement;
