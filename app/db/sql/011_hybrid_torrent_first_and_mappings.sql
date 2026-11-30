-- Beacon Media 011: Hybrid Torrent-First preferences & bidirectional episode mappings (Ani.zip / TVDB / TMDB)

-- 1. Bidirectional (season, episode) <-> absolute_episode cache for Anime / Donghua / Dorama / Series
CREATE TABLE IF NOT EXISTS title_episode_mappings (
    title_id TEXT NOT NULL REFERENCES titles(title_id) ON DELETE CASCADE,
    season_number INTEGER NOT NULL CHECK (season_number >= 0),
    episode_number INTEGER NOT NULL CHECK (episode_number >= 0),
    absolute_episode INTEGER CHECK (absolute_episode IS NULL OR absolute_episode >= 0),
    anidb_episode_id TEXT,
    tvdb_episode_id INTEGER,
    air_date TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (title_id, season_number, episode_number)
);

CREATE INDEX IF NOT EXISTS idx_title_episode_mappings_abs
    ON title_episode_mappings(title_id, absolute_episode);

-- 2. Extend per-profile per-title playback preferences for Hybrid Torrent-First sticky selection
ALTER TABLE profile_title_prefs
    ADD COLUMN preferred_transport TEXT
    CHECK (preferred_transport IN ('torrent', 'http') OR preferred_transport IS NULL);

ALTER TABLE profile_title_prefs
    ADD COLUMN preferred_source_id TEXT;

ALTER TABLE profile_title_prefs
    ADD COLUMN preferred_info_hash TEXT;

ALTER TABLE profile_title_prefs
    ADD COLUMN prefer_transcode INTEGER NOT NULL DEFAULT 0
    CHECK (prefer_transcode IN (0, 1));
