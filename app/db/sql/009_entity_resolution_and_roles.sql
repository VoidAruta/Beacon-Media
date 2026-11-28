-- 009: Cross-provider entity resolution IDs (AniList, TheTVDB, TVmaze) and source roles.

ALTER TABLE title_external_ids ADD COLUMN anilist_id INTEGER;
ALTER TABLE title_external_ids ADD COLUMN thetvdb_id INTEGER;
ALTER TABLE title_external_ids ADD COLUMN tvmaze_id INTEGER;

CREATE INDEX IF NOT EXISTS idx_ext_ids_anilist ON title_external_ids(anilist_id);
CREATE INDEX IF NOT EXISTS idx_ext_ids_thetvdb ON title_external_ids(thetvdb_id);
CREATE INDEX IF NOT EXISTS idx_ext_ids_tvmaze ON title_external_ids(tvmaze_id);

ALTER TABLE sources ADD COLUMN roles_json TEXT NOT NULL DEFAULT '["catalog","streams"]';

UPDATE sources
SET roles_json = CASE
    WHEN provider_key IN ('tmdb_catalog', 'shikimori_catalog', 'anilist_catalog', 'tvmaze_catalog', 'kinopoisk_catalog')
        THEN '["metadata","catalog"]'
    WHEN provider_key = 'playlist_provider'
        THEN '["catalog","streams","playlists"]'
    ELSE '["catalog","streams"]'
END;
