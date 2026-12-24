ALTER TABLE album_discovery_order DROP CONSTRAINT IF EXISTS album_discovery_order_storefront_check;

ALTER TABLE album_discovery_preview ADD COLUMN IF NOT EXISTS storefront VARCHAR(2) NOT NULL DEFAULT 'cn';
ALTER TABLE album_discovery_preview DROP CONSTRAINT IF EXISTS album_discovery_preview_user_id_library_key_day_key;
CREATE UNIQUE INDEX IF NOT EXISTS idx_album_discovery_preview_storefront
    ON album_discovery_preview (user_id, library_key, storefront, day);

ALTER TABLE album_discovery_release ADD COLUMN IF NOT EXISTS storefront VARCHAR(2) NOT NULL DEFAULT 'cn';
ALTER TABLE album_discovery_release DROP CONSTRAINT IF EXISTS album_discovery_release_library_key_album_id_key;
CREATE UNIQUE INDEX IF NOT EXISTS idx_album_discovery_release_storefront
    ON album_discovery_release (library_key, storefront, album_id);
