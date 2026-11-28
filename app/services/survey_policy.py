"""Micro-survey decay policy based on profile_confidence (BACKEND_CONTRACT.md §4)."""
from __future__ import annotations

from app.db.connection import Database
from app.schemas.tv_v1 import (
    SurveyOverride,
    SurveyPolicy,
    SurveyStep2Option,
    SurveyStep2Template,
)


def default_step2_templates() -> dict[str, SurveyStep2Template]:
    return {
        "LIKED": SurveyStep2Template(
            question="Что особенно понравилось?",
            options=[
                SurveyStep2Option(code="GREAT_PLOT", label="Интересный сюжет"),
                SurveyStep2Option(code="GREAT_ACTORS", label="Хорошие актёры"),
                SurveyStep2Option(code="WARM_MOOD", label="Добрая атмосфера"),
            ],
        ),
        "DISLIKED": SurveyStep2Template(
            question="Почему не подошло?",
            options=[
                SurveyStep2Option(code="TOO_BORING", label="Скучно или затянуто"),
                SurveyStep2Option(code="TOO_HEAVY", label="Тяжёлое или мрачное"),
                SurveyStep2Option(code="BAD_VOICEOVER", label="Не понравился перевод"),
            ],
        ),
    }


def compute_survey_policy(profile_confidence: float) -> SurveyPolicy:
    conf = round(max(0.0, min(1.0, float(profile_confidence))), 2)
    if conf < 0.35:
        cooldown = 0
        ask_step2 = True
    elif conf < 0.70:
        cooldown = 1
        ask_step2 = True
    else:
        cooldown = 4
        ask_step2 = False

    return SurveyPolicy(
        profile_confidence=conf,
        ask_on_movie_end=True,
        ask_on_season_end=True,
        ask_on_series_end=True,
        ask_step2=ask_step2,
        cooldown_completed_titles=cooldown,
        auto_dismiss_sec=15,
        step2_templates=default_step2_templates(),
    )


def compute_survey_override(
    profile_confidence: float,
    completed_since_last_survey: int,
) -> SurveyOverride:
    policy = compute_survey_policy(profile_confidence)
    should_ask = completed_since_last_survey >= policy.cooldown_completed_titles
    return SurveyOverride(
        should_ask_on_finish=should_ask,
        ask_step2=policy.ask_step2,
    )


async def adjust_profile_confidence(
    db: Database,
    profile_id: str,
    delta: float,
    *,
    reset_survey_cooldown: bool = False,
    increment_completed_counter: bool = False,
) -> float:
    row = await db.fetchone(
        "SELECT profile_confidence, completed_since_last_survey FROM profiles WHERE profile_id = ?",
        (profile_id,),
    )
    if row is None:
        return 0.0
    current = float(row["profile_confidence"])
    new_conf = round(max(0.0, min(1.0, current + delta)), 4)

    completed_cnt = int(row["completed_since_last_survey"])
    if reset_survey_cooldown:
        completed_cnt = 0
    elif increment_completed_counter:
        completed_cnt += 1

    await db.execute(
        """
        UPDATE profiles
        SET profile_confidence = ?,
            completed_since_last_survey = ?
        WHERE profile_id = ?
        """,
        (new_conf, completed_cnt, profile_id),
    )
    return new_conf
