-- Beacon Media SQLite Schema v2 (002_external_ids.sql)
-- External provider identifiers for unified matching across TMDB, Shikimori, AniLiberty, KinoPoisk, IMDb and HDRezka,
-- plus lightweight direct/proxy flag and lookup index on stream_cache for idempotent TV prefetch.

CREATE TABLE IF NOT EXISTS title_external_ids (
    title_id TEXT PRIMARY KEY REFERENCES titles(title_id) ON DELETE CASCADE,
    tmdb_id INTEGER,
    tmdb_media_type TEXT CHECK (tmdb_media_type IN ('movie', 'tv') OR tmdb_media_type IS NULL),
    imdb_id TEXT,
    kp_id INTEGER,
    shikimori_id TEXT,
    aniliberty_alias TEXT,
    rezka_url TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ext_ids_tmdb ON title_external_ids(tmdb_id, tmdb_media_type);
CREATE INDEX IF NOT EXISTS idx_ext_ids_imdb ON title_external_ids(imdb_id);
CREATE INDEX IF NOT EXISTS idx_ext_ids_kp ON title_external_ids(kp_id);
CREATE INDEX IF NOT EXISTS idx_ext_ids_shiki ON title_external_ids(shikimori_id);
CREATE INDEX IF NOT EXISTS idx_ext_ids_al ON title_external_ids(aniliberty_alias);

ALTER TABLE stream_cache ADD COLUMN use_proxy INTEGER NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS idx_stream_cache_lookup
    ON stream_cache(title_id, episode_id, resolution_height, expires_at DESC);
