-- Stage 3: Strict 3-mode catalog visibility ('playable_only' | 'smart' | 'all') on profiles
ALTER TABLE profiles ADD COLUMN catalog_mode TEXT NOT NULL DEFAULT 'smart'
    CHECK (catalog_mode IN ('playable_only', 'smart', 'all'));
