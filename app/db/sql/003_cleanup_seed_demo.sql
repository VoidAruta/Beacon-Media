-- Beacon Media SQLite Schema v3 (003_cleanup_seed_demo.sql)
-- Remove all legacy demo seed_demo titles/episodes and disable src_seed_demo in production databases.

DELETE FROM episodes
WHERE title_id IN (SELECT title_id FROM titles WHERE source_id = 'src_seed_demo');

DELETE FROM titles
WHERE source_id = 'src_seed_demo';

UPDATE sources
SET enabled = 0,
    updated_at = CURRENT_TIMESTAMP
WHERE source_id = 'src_seed_demo' OR provider_key = 'seed_demo';
