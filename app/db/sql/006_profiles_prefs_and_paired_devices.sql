-- Beacon Media 006: Per-profile title playback prefs, paired_devices cast allowlist, and Shikimori .io migration

-- 1. Server-side per-profile voiceover & quality preferences per title (synced across PC / Mobile / TV)
CREATE TABLE IF NOT EXISTS profile_title_prefs (
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    studio_name TEXT,
    audio_type TEXT NOT NULL DEFAULT 'DUB' CHECK (audio_type IN ('DUB', 'SUB', 'ORIGINAL')),
    max_height INTEGER NOT NULL DEFAULT 1080 CHECK (max_height BETWEEN 360 AND 2160),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_id, title_id)
);
CREATE INDEX IF NOT EXISTS idx_profile_title_prefs_profile ON profile_title_prefs(profile_id, updated_at DESC);

-- 2. Paired TVs & Cast targets with explicit allow_cast opt-in
CREATE TABLE IF NOT EXISTS paired_devices (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    device_type TEXT NOT NULL DEFAULT 'ANDROID_TV'
        CHECK (device_type IN ('ANDROID_TV', 'WEB_BROWSER', 'MOBILE', 'OTHER')),
    endpoint_or_client_id TEXT NOT NULL,
    profile_id TEXT NOT NULL REFERENCES profiles(profile_id) ON DELETE CASCADE,
    allow_cast INTEGER NOT NULL DEFAULT 1 CHECK (allow_cast IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paired_devices_profile ON paired_devices(profile_id);
CREATE INDEX IF NOT EXISTS idx_paired_devices_cast ON paired_devices(allow_cast);

-- 3. Extend devices table with allow_cast & device_type while keeping /api/v1/devices/register backward-compatible
ALTER TABLE devices ADD COLUMN allow_cast INTEGER NOT NULL DEFAULT 1;
ALTER TABLE devices ADD COLUMN device_type TEXT NOT NULL DEFAULT 'ANDROID_TV';

-- Backfill any existing registered devices into paired_devices
INSERT OR IGNORE INTO paired_devices (
    id, name, device_type, endpoint_or_client_id, profile_id, allow_cast, created_at, updated_at
)
SELECT device_id, device_name, 'ANDROID_TV', device_id, profile_id, 1, created_at, updated_at
FROM devices;

-- 4. Migrate legacy Shikimori domain (301 Moved Permanently: shikimori.one -> shikimori.io)
UPDATE sources
SET base_url = REPLACE(base_url, 'https://shikimori.one', 'https://shikimori.io'),
    config_json = REPLACE(config_json, 'https://shikimori.one', 'https://shikimori.io')
WHERE base_url LIKE '%shikimori.one%' OR config_json LIKE '%shikimori.one%';
