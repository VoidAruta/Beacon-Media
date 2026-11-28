"""Onboarding 5-step quiz and idempotent submission service."""
from __future__ import annotations

import json

from app.core.time_utils import normalize_client_timestamp, now_iso, to_iso_utc, utc_now
from app.db.connection import Database
from app.schemas.tv_v1 import (
    BlitzItem,
    OnboardingQuizResponse,
    OnboardingSubmitRequest,
    OnboardingSubmitResponse,
    QuizGroup,
    QuizOption,
    QuizStep,
)
from app.services.recommender import (
    apply_tag_weight_deltas,
    apply_title_event_delta,
    get_allowed_kinds,
)
from app.services.survey_policy import adjust_profile_confidence


async def get_onboarding_quiz(
    db: Database,
    profile: dict,
) -> OnboardingQuizResponse:
    allowed_kinds = get_allowed_kinds(profile)
    placeholders = ",".join("?" for _ in allowed_kinds)
    rows = await db.fetchall(
        f"""
        SELECT title_id, title, year, blitz_short_line, short_tagline, poster_url
        FROM titles
        WHERE content_kind IN ({placeholders})
          AND is_calibration_blitz = 1
        ORDER BY rating DESC, year DESC
        LIMIT 10
        """,
        tuple(allowed_kinds),
    )

    blitz_items = [
        BlitzItem(
            title_id=str(r["title_id"]),
            title=str(r["title"]),
            year=int(r["year"]),
            short_line=str(r["blitz_short_line"] or r["short_tagline"]),
            poster_url=r["poster_url"] or None,
        )
        for r in rows
    ]

    steps = [
        QuizStep(
            step_number=1,
            step_key="format_and_pace",
            title="Что вам удобнее смотреть?",
            subtitle="Можно выбрать несколько вариантов",
            selection_mode="MULTI_GROUPED",
            groups=[
                QuizGroup(
                    group_key="format",
                    group_title="Длительность",
                    options=[
                        QuizOption(code="MOVIES_EVENING", label="Фильмы на вечер"),
                        QuizOption(code="SHORT_SERIES", label="Короткие сериалы (4–8 серий)"),
                        QuizOption(code="LONG_SERIES", label="Длинные сериалы"),
                    ],
                ),
                QuizGroup(
                    group_key="pace",
                    group_title="Настроение и ритм",
                    options=[
                        QuizOption(code="DYNAMIC", label="Подинамичнее"),
                        QuizOption(code="CALM", label="Спокойный сюжет"),
                    ],
                ),
            ],
        ),
        QuizStep(
            step_number=2,
            step_key="favorite_topics",
            title="Какие темы вам интересны?",
            subtitle="Выберите всё, что нравится",
            selection_mode="MULTI",
            options=[
                QuizOption(code="DETECTIVE_MYSTERY", label="Расследования и тайны"),
                QuizOption(code="FAMILY_STORIES", label="Семейные истории"),
                QuizOption(code="HISTORY", label="История и эпохи"),
                QuizOption(code="LIGHT_COMEDY", label="Лёгкий юмор и комедии"),
                QuizOption(code="DOCTORS_FATES", label="Про врачей и судьбы"),
                QuizOption(code="NATURE_TRAVEL", label="Путешествия и природа"),
            ],
        ),
        QuizStep(
            step_number=3,
            step_key="stop_filters",
            title="Что точно НЕ показывать?",
            subtitle="Мы полностью уберём это с экрана",
            selection_mode="MULTI",
            options=[
                QuizOption(code="GORE_VIOLENCE", label="Жестокость и кровь"),
                QuizOption(code="HORROR_MYSTIC", label="Ужасы и мистика"),
                QuizOption(code="HOPELESS_DRAMA", label="Тяжёлая безысходная драма"),
                QuizOption(code="VULGAR_HUMOR", label="Пошлый юмор"),
                QuizOption(code="OLD_BW", label="Старое чёрно-белое кино"),
            ],
        ),
        QuizStep(
            step_number=4,
            step_key="origin_and_era",
            title="Какие страны и годы ближе?",
            subtitle="Выберите подходящие варианты",
            selection_mode="MULTI_GROUPED",
            groups=[
                QuizGroup(
                    group_key="origin",
                    group_title="Страны",
                    options=[
                        QuizOption(code="RUSSIAN", label="Отечественные"),
                        QuizOption(code="WESTERN", label="Западные и европейские"),
                        QuizOption(code="TURKISH", label="Турецкие"),
                        QuizOption(code="ASIAN", label="Азиатские"),
                    ],
                ),
                QuizGroup(
                    group_key="era",
                    group_title="Эпоха",
                    options=[
                        QuizOption(code="MODERN", label="Современные"),
                        QuizOption(code="CLASSIC", label="Классика"),
                        QuizOption(code="ANY", label="Не важно"),
                    ],
                ),
            ],
        ),
        QuizStep(
            step_number=5,
            step_key="calibration_blitz",
            title="Знакомы ли вам эти фильмы и сериалы?",
            subtitle="Это поможет сразу подобрать лучшие рекомендации",
            selection_mode="BLITZ",
            blitz_items=blitz_items,
        ),
    ]

    return OnboardingQuizResponse(quiz_version="onb-v1", steps=steps)


async def submit_onboarding(
    db: Database,
    profile_id: str,
    payload: OnboardingSubmitRequest,
    *,
    half_life_days: float = 35.0,
) -> OnboardingSubmitResponse:
    """Idempotent onboarding submission keyed by submission_id."""
    existing = await db.fetchone(
        "SELECT submission_id FROM onboarding_submissions WHERE submission_id = ?",
        (payload.submission_id,),
    )
    if existing is not None:
        prof = await db.fetchone(
            "SELECT home_version FROM profiles WHERE profile_id = ?",
            (profile_id,),
        )
        ver = int(prof["home_version"]) if prof else 1
        return OnboardingSubmitResponse(
            status="accepted",
            snapshot_version=f"v-{ver}",
            should_refresh_home=True,
        )

    now_dt = utc_now()
    now_str = to_iso_utc(now_dt)
    assert now_str is not None
    client_dt, _ = normalize_client_timestamp(payload.client_timestamp, now_dt)
    client_ts_str = to_iso_utc(client_dt) or now_str

    await db.execute(
        """
        INSERT INTO onboarding_submissions (
            submission_id, profile_id, quiz_version, answers_json, client_timestamp, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            payload.submission_id,
            profile_id,
            payload.quiz_version,
            payload.answers.model_dump_json(),
            client_ts_str,
            now_str,
        ),
    )

    # Replace stop filters from step 3
    await db.execute(
        "DELETE FROM profile_stop_filters WHERE profile_id = ?",
        (profile_id,),
    )
    for code in payload.answers.stop_filters:
        await db.execute(
            """
            INSERT OR IGNORE INTO profile_stop_filters (profile_id, filter_code, created_at)
            VALUES (?, ?, ?)
            """,
            (profile_id, code, now_str),
        )

    # Seed initial tag weights
    deltas: list[tuple[str, str, float]] = []
    for fmt in payload.answers.format:
        deltas.append(("FORMAT", fmt, 2.0))
    for pace in payload.answers.pace:
        deltas.append(("PACE", pace, 2.0))
    for topic in payload.answers.favorite_topics:
        deltas.append(("TOPIC", topic, 3.5))
    for origin in payload.answers.origin:
        deltas.append(("ORIGIN", origin, 2.0))
    for era in payload.answers.era:
        if era != "ANY":
            deltas.append(("ERA", era, 1.5))

    await apply_tag_weight_deltas(
        db, profile_id, deltas, now=now_dt, half_life_days=half_life_days
    )

    # Process calibration blitz items
    for blitz in payload.answers.blitz:
        title_row = await db.fetchone(
            "SELECT title_id, series_status FROM titles WHERE title_id = ?",
            (blitz.title_id,),
        )
        if title_row is None:
            continue
        if blitz.reaction == "LIKED_OR_WATCHED":
            watched_state = (
                "WAITING_NEW_SEASON"
                if str(title_row["series_status"]) == "ONGOING"
                else "WATCHED"
            )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, web_list_status,
                    user_rating, completed_at, last_watched_at, updated_at
                ) VALUES (?, ?, ?, 'COMPLETED', 'LIKED', ?, ?, ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    watch_state = excluded.watch_state,
                    web_list_status = 'COMPLETED',
                    user_rating = 'LIKED',
                    completed_at = COALESCE(profile_title_state.completed_at, excluded.completed_at),
                    updated_at = excluded.updated_at
                """,
                (profile_id, blitz.title_id, watched_state, now_str, now_str, now_str),
            )
            await apply_title_event_delta(
                db, profile_id, blitz.title_id, 2.5, now=now_dt, half_life_days=half_life_days
            )
        elif blitz.reaction == "WANT_TO_WATCH":
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, web_list_status,
                    want_to_watch_boost, updated_at
                ) VALUES (?, ?, 'UNWATCHED', 'PLANNED', 3.5, ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    want_to_watch_boost = 3.5,
                    updated_at = excluded.updated_at
                """,
                (profile_id, blitz.title_id, now_str),
            )
            await apply_title_event_delta(
                db, profile_id, blitz.title_id, 1.5, now=now_dt, half_life_days=half_life_days
            )
        elif blitz.reaction == "NOT_FOR_ME":
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, web_list_status, updated_at
                ) VALUES (?, ?, 'HIDDEN', 'NONE', ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    watch_state = 'HIDDEN',
                    updated_at = excluded.updated_at
                """,
                (profile_id, blitz.title_id, now_str),
            )
            await apply_title_event_delta(
                db, profile_id, blitz.title_id, -1.5, now=now_dt, half_life_days=half_life_days
            )

    # Mark onboarding complete, raise profile confidence, and bump snapshot versions
    await db.execute(
        """
        UPDATE profiles
        SET onboarding_completed = 1,
            onboarding_version = ?,
            home_version = home_version + 1,
            catalog_version = catalog_version + 1,
            updated_at = ?
        WHERE profile_id = ?
        """,
        (payload.quiz_version, now_str, profile_id),
    )
    await adjust_profile_confidence(db, profile_id, 0.20)

    prof = await db.fetchone(
        "SELECT home_version FROM profiles WHERE profile_id = ?",
        (profile_id,),
    )
    ver = int(prof["home_version"]) if prof else 2
    return OnboardingSubmitResponse(
        status="accepted",
        snapshot_version=f"v-{ver}",
        should_refresh_home=True,
    )
