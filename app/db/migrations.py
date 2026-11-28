"""Versioned SQLite migration runner and default profiles bootstrapper."""
from __future__ import annotations

import json
from pathlib import Path

from app.core.config import default_remote_config
from app.core.time_utils import now_iso
from app.db.connection import Database


SQL_DIR = Path(__file__).resolve().parent / "sql"


async def run_migrations(db: Database) -> list[int]:
    """Apply all pending SQL migration scripts from app/db/sql/."""
    await db.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at TEXT NOT NULL
        );
        """
    )
    rows = await db.fetchall("SELECT version FROM schema_migrations")
    applied = {int(r["version"]) for r in rows}

    migration_files = sorted(SQL_DIR.glob("*.sql"))
    newly_applied: list[int] = []
    for path in migration_files:
        prefix = path.stem.split("_", 1)[0]
        version = int(prefix)
        if version in applied:
            continue
        sql_text = path.read_text(encoding="utf-8")
        await db.executescript(sql_text)
        await db.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, path.name, now_iso()),
        )
        newly_applied.append(version)

    await ensure_default_profiles(db)
    return newly_applied


async def ensure_default_profiles(db: Database) -> None:
    """Create the default senior_tv and web_full profiles if they do not exist."""
    now = now_iso()
    remote_cfg = json.dumps(default_remote_config(), ensure_ascii=False)

    defaults = [
        (
            "prof_grandma_01",
            "Бабушка (Гостиная)",
            "senior_tv",
            json.dumps(["MOVIE", "SERIES"]),
            0,
            None,
            0.20,
            "Фильмы и сериалы, без аниме и ужасов",
        ),
        (
            "prof_main_web",
            "Основной (ПК)",
            "web_full",
            json.dumps(["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]),
            1,
            "onb-v1",
            0.65,
            "Все категории, включая аниме, донхуа и дорамы",
        ),
    ]

    for (
        profile_id,
        display_name,
        ui_mode,
        allowed_kinds_json,
        onboarding_completed,
        onboarding_version,
        confidence,
        summary,
    ) in defaults:
        await db.execute(
            """
            INSERT OR IGNORE INTO profiles (
                profile_id, display_name, ui_mode, allowed_kinds_json,
                onboarding_completed, onboarding_version, profile_confidence,
                completed_since_last_survey, content_filters_summary,
                remote_config_json, home_version, catalog_version, tv_version,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 1, 1, 1, ?, ?)
            """,
            (
                profile_id,
                display_name,
                ui_mode,
                allowed_kinds_json,
                onboarding_completed,
                onboarding_version,
                confidence,
                summary,
                remote_cfg,
                now,
                now,
            ),
        )

    # Default stop filters for senior_tv profile so scary/gore content is never shown out of the box
    for code in ("GORE_VIOLENCE", "HORROR_MYSTIC"):
        await db.execute(
            """
            INSERT OR IGNORE INTO profile_stop_filters (profile_id, filter_code, created_at)
            VALUES ('prof_grandma_01', ?, ?)
            """,
            (code, now),
        )
