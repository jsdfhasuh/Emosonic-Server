CREATE UNIQUE INDEX IF NOT EXISTS idx_discovery_day_position
    ON album_discovery_placement (user_id, day, position);
ALTER TABLE album_discovery_placement
    DROP CONSTRAINT IF EXISTS album_discovery_placement_user_id_day_key;
