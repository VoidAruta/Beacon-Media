"""Outbox batch event sync with 30-day idempotency, clock-skew fix, LWW + exceptions."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from app.core.beacon_bridge import beacon_bridge
from app.core.time_utils import (
    normalize_client_timestamp,
    parse_iso_utc,
    to_iso_utc,
    utc_now,
)
from app.db.connection import Database
from app.schemas.tv_v1 import (
    ProgressOverride,
    RejectedEvent,
    SyncEvent,
    SyncEventsRequest,
    SyncEventsResponse,
)
from app.services.recommender import apply_title_event_delta
from app.services.survey_policy import adjust_profile_confidence


SUPPORTED_EVENT_TYPES = {
    "PLAYBACK_PROGRESS",
    "EPISODE_COMPLETED",
    "BINGE_CONTINUED",
    "BINGE_CANCELLED",
    "BINGE_SLEEP_STOPPED",
    "REWATCH_STARTED",
    "CARD_OPENED_AND_DISMISSED",
    "DROPPED_EARLY",
    "SURVEY_ANSWERED",
    "TV_CHANNEL_WATCHED",
    "PLAYBACK_RECOVERY",
    "PLAYBACK_ERROR",
}


async def _find_next_episode(
    db: Database,
    title_id: str,
    season_number: int,
    episode_number: int,
) -> dict[str, Any] | None:
    row = await db.fetchone(
        """
        SELECT episode_id, season_number, episode_number, duration_sec
        FROM episodes
        WHERE title_id = ?
          AND (
              (season_number = ? AND episode_number > ?)
              OR season_number > ?
          )
        ORDER BY season_number ASC, episode_number ASC
        LIMIT 1
        """,
        (title_id, season_number, episode_number, season_number),
    )
    return dict(row) if row is not None else None


async def _resolve_episode_row(
    db: Database, title_id: str, episode_id: str | None
) -> dict[str, Any] | None:
    if not title_id or not episode_id:
        return None
    row = await db.fetchone(
        "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
        (title_id, episode_id),
    )
    return dict(row) if row is not None else None


async def _penalize_voiceover_studio(
    db: Database,
    profile_id: str,
    title_id: str,
    explicit_studio: str | None,
    now_str: str,
) -> str | None:
    """Apply studio penalty on BAD_VOICEOVER without touching genre tag weights."""
    title_row = await db.fetchone(
        "SELECT content_kind FROM titles WHERE title_id = ?",
        (title_id,),
    )
    content_kind = str(title_row["content_kind"]) if title_row else "ALL"

    studio_name = explicit_studio
    audio_type = "DUB"
    if not studio_name:
        # Look up the most recently resolved stream studio for this profile & title
        cache_row = await db.fetchone(
            """
            SELECT studio_name, audio_type
            FROM stream_cache
            WHERE title_id = ? AND (profile_id = ? OR profile_id IS NULL)
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (title_id, profile_id),
        )
        if cache_row is not None:
            studio_name = str(cache_row["studio_name"])
            audio_type = str(cache_row["audio_type"])
        else:
            # Fallback to first available audio track on episode
            ep_row = await db.fetchone(
                "SELECT available_audio_json FROM episodes WHERE title_id = ? LIMIT 1",
                (title_id,),
            )
            if ep_row is not None:
                try:
                    tracks = json.loads(str(ep_row["available_audio_json"]))
                    if tracks:
                        studio_name = str(tracks[0].get("studio_name") or "default")
                        audio_type = str(tracks[0].get("audio_type") or "DUB")
                except Exception:
                    pass
    if not studio_name:
        return None

    await db.execute(
        """
        INSERT INTO profile_voiceover_prefs (
            profile_id, content_kind, studio_name, audio_type, priority_score, updated_at
        ) VALUES (?, ?, ?, ?, -5.0, ?)
        ON CONFLICT(profile_id, content_kind, studio_name, audio_type) DO UPDATE SET
            priority_score = profile_voiceover_prefs.priority_score - 5.0,
            updated_at = excluded.updated_at
        """,
        (profile_id, content_kind, studio_name, audio_type, now_str),
    )
    return studio_name


async def process_sync_batch(
    db: Database,
    device_id: str,
    profile_id: str,
    request: SyncEventsRequest,
    *,
    half_life_days: float = 35.0,
    dismiss_cooldown_days: int = 7,
) -> SyncEventsResponse:
    server_now = utc_now()
    server_now_str = to_iso_utc(server_now)
    assert server_now_str is not None

    accepted: list[str] = []
    duplicates: list[str] = []
    rejected: list[RejectedEvent] = []
    overrides: list[ProgressOverride] = []
    override_keys: set[tuple[str, str]] = set()
    home_changed = False
    tv_changed = False

    for idx, ev in enumerate(request.events):
        # 1. Idempotency check (30-day table)
        dup = await db.fetchone(
            "SELECT event_id FROM processed_events WHERE event_id = ?",
            (ev.event_id,),
        )
        if dup is not None:
            duplicates.append(ev.event_id)
            continue

        if ev.event_type not in SUPPORTED_EVENT_TYPES:
            rejected.append(
                RejectedEvent(
                    event_id=ev.event_id,
                    code="UNKNOWN_EVENT_TYPE",
                    message=f"Unsupported event_type '{ev.event_type}'",
                )
            )
            continue

        event_dt, _was_skewed = normalize_client_timestamp(
            ev.client_timestamp, server_now
        )
        event_ts_str = to_iso_utc(event_dt) or server_now_str
        p = ev.payload

        try:
            async with db.savepoint(f"sp_evt_{idx}"):
                changed_home, changed_tv, override = await _handle_single_event(
                    db=db,
                    device_id=device_id,
                    profile_id=profile_id,
                    event=ev,
                    payload=p,
                    event_dt=event_dt,
                    event_ts_str=event_ts_str,
                    server_now=server_now,
                    server_now_str=server_now_str,
                    half_life_days=half_life_days,
                    dismiss_cooldown_days=dismiss_cooldown_days,
                )
                await db.execute(
                    """
                    INSERT INTO processed_events (event_id, profile_id, device_id, event_type, processed_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ev.event_id, profile_id, device_id, ev.event_type, server_now_str),
                )
        except (ValueError, sqlite3.IntegrityError) as exc:
            rejected.append(
                RejectedEvent(
                    event_id=ev.event_id,
                    code="INVALID_PAYLOAD",
                    message=str(exc),
                )
            )
            continue

        accepted.append(ev.event_id)
        if changed_home:
            home_changed = True
        if changed_tv:
            tv_changed = True
        if override is not None:
            key = (override.title_id, override.episode_id)
            if key not in override_keys:
                override_keys.add(key)
                overrides.append(override)

    # Also collect any recent CURATOR_ADMIN progress overrides not already in overrides
    recent_cutoff = to_iso_utc(server_now - timedelta(hours=24))
    curator_rows = await db.fetchall(
        """
        SELECT title_id, episode_id, position_sec, updated_at, source
        FROM watch_progress
        WHERE profile_id = ? AND source = 'CURATOR_ADMIN' AND updated_at >= ?
        ORDER BY updated_at DESC
        LIMIT 20
        """,
        (profile_id, recent_cutoff),
    )
    for cr in curator_rows:
        key = (str(cr["title_id"]), str(cr["episode_id"]))
        if key not in override_keys:
            override_keys.add(key)
            overrides.append(
                ProgressOverride(
                    title_id=str(cr["title_id"]),
                    episode_id=str(cr["episode_id"]),
                    position_sec=int(cr["position_sec"]),
                    updated_at=str(cr["updated_at"]),
                    source=str(cr["source"]),
                )
            )

    if home_changed or tv_changed:
        await db.bump_profile_versions(profile_id, home=home_changed, tv=tv_changed)

    prof = await db.fetchone(
        "SELECT home_version FROM profiles WHERE profile_id = ?",
        (profile_id,),
    )
    home_ver = int(prof["home_version"]) if prof else 1

    return SyncEventsResponse(
        server_time=server_now_str,
        accepted_event_ids=accepted,
        duplicate_event_ids=duplicates,
        rejected_events=rejected,
        should_refresh_home=home_changed,
        snapshot_version=f"v-{home_ver}",
        progress_overrides=overrides,
    )


async def _handle_single_event(
    *,
    db: Database,
    device_id: str,
    profile_id: str,
    event: SyncEvent,
    payload: dict[str, Any],
    event_dt: datetime,
    event_ts_str: str,
    server_now: datetime,
    server_now_str: str,
    half_life_days: float,
    dismiss_cooldown_days: int,
) -> tuple[bool, bool, ProgressOverride | None]:
    etype = event.event_type

    if etype == "PLAYBACK_PROGRESS":
        title_id = str(payload.get("title_id") or "")
        episode_id = str(payload.get("episode_id") or "")
        ep = await _resolve_episode_row(db, title_id, episode_id)
        if ep is None:
            raise ValueError("Unknown title_id or episode_id for PLAYBACK_PROGRESS")

        position_sec = max(0, int(payload.get("position_sec", 0)))
        duration_sec = max(0, int(payload.get("duration_sec") or ep["duration_sec"] or 0))
        season_number = int(payload.get("season_number", ep["season_number"]))
        episode_number = int(payload.get("episode_number", ep["episode_number"]))
        is_rewatch = bool(payload.get("is_rewatch", False))

        existing = await db.fetchone(
            """
            SELECT position_sec, is_completed, is_rewatch, source, updated_at
            FROM watch_progress
            WHERE profile_id = ? AND title_id = ? AND episode_id = ?
            """,
            (profile_id, title_id, episode_id),
        )
        if existing is not None:
            existing_dt = parse_iso_utc(str(existing["updated_at"]))
            if existing_dt is not None:
                diff_sec = (event_dt - existing_dt).total_seconds()
                # Exception 1: EPISODE_COMPLETED beats incomplete PLAYBACK_PROGRESS within 60s
                if int(existing["is_completed"]) == 1 and not is_rewatch and abs(diff_sec) < 60:
                    return (
                        False,
                        False,
                        ProgressOverride(
                            title_id=title_id,
                            episode_id=episode_id,
                            position_sec=int(existing["position_sec"]),
                            updated_at=str(existing["updated_at"]),
                            source=str(existing["source"]),
                        ),
                    )
                # General LWW: server has strictly fresher timestamp
                if diff_sec < 0:
                    return (
                        False,
                        False,
                        ProgressOverride(
                            title_id=title_id,
                            episode_id=episode_id,
                            position_sec=int(existing["position_sec"]),
                            updated_at=str(existing["updated_at"]),
                            source=str(existing["source"]),
                        ),
                    )

        await db.execute(
            """
            INSERT INTO watch_progress (
                profile_id, title_id, episode_id, season_number, episode_number,
                position_sec, duration_sec, is_completed, is_rewatch, source,
                updated_at, server_received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, 'TV_CLIENT', ?, ?)
            ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                position_sec = excluded.position_sec,
                duration_sec = excluded.duration_sec,
                is_completed = CASE WHEN excluded.is_rewatch = 1 THEN 0 ELSE watch_progress.is_completed END,
                is_rewatch = excluded.is_rewatch,
                source = 'TV_CLIENT',
                updated_at = excluded.updated_at,
                server_received_at = excluded.server_received_at
            """,
            (
                profile_id,
                title_id,
                episode_id,
                season_number,
                episode_number,
                position_sec,
                duration_sec,
                1 if is_rewatch else 0,
                event_ts_str,
                server_now_str,
            ),
        )
        await db.execute(
            """
            INSERT INTO profile_title_state (
                profile_id, title_id, watch_state, web_list_status,
                current_episode_id, last_watched_at, updated_at
            ) VALUES (?, ?, 'IN_PROGRESS', 'WATCHING', ?, ?, ?)
            ON CONFLICT(profile_id, title_id) DO UPDATE SET
                watch_state = 'IN_PROGRESS',
                web_list_status = 'WATCHING',
                current_episode_id = excluded.current_episode_id,
                new_episode_id = NULL,
                last_watched_at = excluded.last_watched_at,
                updated_at = excluded.updated_at
            """,
            (profile_id, title_id, episode_id, event_ts_str, event_ts_str),
        )
        if duration_sec > 0 and position_sec >= int(duration_sec * 0.85):
            try:
                await db.execute(
                    """
                    UPDATE cached_episodes
                    SET watched_at = COALESCE(watched_at, ?), updated_at = ?
                    WHERE episode_id = ? AND status = 'READY'
                    """,
                    (server_now_str, server_now_str, episode_id),
                )
            except Exception:
                pass
        return True, False, None

    if etype == "EPISODE_COMPLETED":
        title_id = str(payload.get("title_id") or "")
        episode_id = str(payload.get("episode_id") or "")
        ep = await _resolve_episode_row(db, title_id, episode_id)
        if ep is None:
            raise ValueError("Unknown title_id or episode_id for EPISODE_COMPLETED")

        title_row = await db.fetchone(
            "SELECT type, series_status FROM titles WHERE title_id = ?",
            (title_id,),
        )
        if title_row is None:
            raise ValueError("Unknown title_id for EPISODE_COMPLETED")

        season_number = int(payload.get("season_number", ep["season_number"]))
        episode_number = int(payload.get("episode_number", ep["episode_number"]))
        duration_sec = int(ep["duration_sec"] or 0)

        # Exception 1: EPISODE_COMPLETED wins over incomplete PLAYBACK_PROGRESS within 60s
        existing = await db.fetchone(
            """
            SELECT position_sec, is_completed, source, updated_at
            FROM watch_progress
            WHERE profile_id = ? AND title_id = ? AND episode_id = ?
            """,
            (profile_id, title_id, episode_id),
        )
        if existing is not None:
            existing_dt = parse_iso_utc(str(existing["updated_at"]))
            if existing_dt is not None:
                diff_sec = (event_dt - existing_dt).total_seconds()
                if diff_sec < -60:
                    return (
                        False,
                        False,
                        ProgressOverride(
                            title_id=title_id,
                            episode_id=episode_id,
                            position_sec=int(existing["position_sec"]),
                            updated_at=str(existing["updated_at"]),
                            source=str(existing["source"]),
                        ),
                    )

        await db.execute(
            """
            INSERT INTO watch_progress (
                profile_id, title_id, episode_id, season_number, episode_number,
                position_sec, duration_sec, is_completed, is_rewatch, source,
                updated_at, server_received_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, 'TV_CLIENT', ?, ?)
            ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                position_sec = excluded.position_sec,
                duration_sec = excluded.duration_sec,
                is_completed = 1,
                is_rewatch = 0,
                source = 'TV_CLIENT',
                updated_at = excluded.updated_at,
                server_received_at = excluded.server_received_at
            """,
            (
                profile_id,
                title_id,
                episode_id,
                season_number,
                episode_number,
                duration_sec,
                duration_sec,
                event_ts_str,
                server_now_str,
            ),
        )

        # Positive taste signal (+1.0)
        await apply_title_event_delta(
            db, profile_id, title_id, 1.0, now=event_dt, half_life_days=half_life_days
        )

        try:
            await db.execute(
                """
                UPDATE cached_episodes
                SET watched_at = COALESCE(watched_at, ?), updated_at = ?
                WHERE episode_id = ? AND status = 'READY'
                """,
                (server_now_str, server_now_str, episode_id),
            )
        except Exception:
            pass

        # Determine next episode or title completion
        next_ep_id = payload.get("next_episode_id")
        next_ep = None
        if next_ep_id:
            next_ep = await _resolve_episode_row(db, title_id, str(next_ep_id))
        if next_ep is None and str(title_row["type"]) == "SERIES":
            next_ep = await _find_next_episode(db, title_id, season_number, episode_number)

        is_series_finale = bool(payload.get("is_series_finale", False))
        is_season_finale = bool(payload.get("is_season_finale", False))
        is_movie = str(title_row["type"]) == "MOVIE"

        if is_movie or is_series_finale or next_ep is None:
            final_state = (
                "WAITING_NEW_SEASON"
                if (not is_movie and str(title_row["series_status"]) == "ONGOING")
                else "WATCHED"
            )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, web_list_status,
                    current_episode_id, new_episode_id, completed_at, last_watched_at, updated_at
                ) VALUES (?, ?, ?, 'COMPLETED', NULL, NULL, ?, ?, ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    watch_state = excluded.watch_state,
                    web_list_status = 'COMPLETED',
                    current_episode_id = NULL,
                    new_episode_id = NULL,
                    completed_at = excluded.completed_at,
                    last_watched_at = excluded.last_watched_at,
                    updated_at = excluded.updated_at
                """,
                (profile_id, title_id, final_state, event_ts_str, event_ts_str, event_ts_str),
            )
            await adjust_profile_confidence(
                db, profile_id, 0.04, increment_completed_counter=True
            )
        else:
            # Queue next episode at 00:00 in Continue Watching
            nxt_id = str(next_ep["episode_id"])
            await db.execute(
                """
                INSERT INTO watch_progress (
                    profile_id, title_id, episode_id, season_number, episode_number,
                    position_sec, duration_sec, is_completed, is_rewatch, source,
                    updated_at, server_received_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 0, 'TV_CLIENT', ?, ?)
                ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    server_received_at = excluded.server_received_at
                """,
                (
                    profile_id,
                    title_id,
                    nxt_id,
                    int(next_ep["season_number"]),
                    int(next_ep["episode_number"]),
                    int(next_ep["duration_sec"] or 0),
                    event_ts_str,
                    server_now_str,
                ),
            )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, web_list_status,
                    current_episode_id, new_episode_id, last_watched_at, updated_at
                ) VALUES (?, ?, 'IN_PROGRESS', 'WATCHING', ?, NULL, ?, ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    watch_state = 'IN_PROGRESS',
                    web_list_status = 'WATCHING',
                    current_episode_id = excluded.current_episode_id,
                    new_episode_id = NULL,
                    last_watched_at = excluded.last_watched_at,
                    updated_at = excluded.updated_at
                """,
                (profile_id, title_id, nxt_id, event_ts_str, event_ts_str),
            )
            if is_season_finale:
                await adjust_profile_confidence(
                    db, profile_id, 0.03, increment_completed_counter=True
                )
        return True, False, None

    if etype == "BINGE_CONTINUED":
        title_id = str(payload.get("title_id") or "")
        if not title_id:
            raise ValueError("Missing title_id for BINGE_CONTINUED")
        exists = await db.fetchone(
            "SELECT 1 FROM titles WHERE title_id = ?", (title_id,)
        )
        if exists is None:
            raise ValueError(f"Unknown title_id '{title_id}' for BINGE_CONTINUED")
        await apply_title_event_delta(
            db, profile_id, title_id, 1.5, now=event_dt, half_life_days=half_life_days
        )
        return True, False, None

    if etype in ("BINGE_CANCELLED", "BINGE_SLEEP_STOPPED"):
        # Neutral signals: explicitly do NOT penalize tastes
        return False, False, None

    if etype == "REWATCH_STARTED":
        title_id = str(payload.get("title_id") or "")
        episode_id = str(payload.get("episode_id") or "")
        ep = await _resolve_episode_row(db, title_id, episode_id)
        if ep is None:
            raise ValueError("Unknown title_id or episode_id for REWATCH_STARTED")

        # Exception 2: REWATCH_STARTED legitimately resets progress to 00:00 and restores Continue Watching
        await db.execute(
            """
            INSERT INTO watch_progress (
                profile_id, title_id, episode_id, season_number, episode_number,
                position_sec, duration_sec, is_completed, is_rewatch, source,
                updated_at, server_received_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, 0, 1, 'TV_CLIENT', ?, ?)
            ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                position_sec = 0,
                is_completed = 0,
                is_rewatch = 1,
                source = 'TV_CLIENT',
                updated_at = excluded.updated_at,
                server_received_at = excluded.server_received_at
            """,
            (
                profile_id,
                title_id,
                episode_id,
                int(ep["season_number"]),
                int(ep["episode_number"]),
                int(ep["duration_sec"] or 0),
                event_ts_str,
                server_now_str,
            ),
        )
        await db.execute(
            """
            INSERT INTO profile_title_state (
                profile_id, title_id, watch_state, web_list_status,
                current_episode_id, last_watched_at, updated_at
            ) VALUES (?, ?, 'IN_PROGRESS', 'WATCHING', ?, ?, ?)
            ON CONFLICT(profile_id, title_id) DO UPDATE SET
                watch_state = 'IN_PROGRESS',
                web_list_status = 'WATCHING',
                current_episode_id = excluded.current_episode_id,
                last_watched_at = excluded.last_watched_at,
                updated_at = excluded.updated_at
            """,
            (profile_id, title_id, episode_id, event_ts_str, event_ts_str),
        )
        await apply_title_event_delta(
            db, profile_id, title_id, 2.5, now=event_dt, half_life_days=half_life_days
        )
        return True, False, None

    if etype == "CARD_OPENED_AND_DISMISSED":
        title_id = str(payload.get("title_id") or "")
        if not title_id:
            raise ValueError("Missing title_id for CARD_OPENED_AND_DISMISSED")
        dwell_ms = int(payload.get("dwell_time_ms", 0))
        if dwell_ms >= 3000:
            dismiss_until = to_iso_utc(event_dt + timedelta(days=dismiss_cooldown_days))
            await apply_title_event_delta(
                db, profile_id, title_id, -0.3, now=event_dt, half_life_days=half_life_days
            )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, dismissed_until, updated_at
                ) VALUES (?, ?, 'UNWATCHED', ?, ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    dismissed_until = excluded.dismissed_until,
                    updated_at = excluded.updated_at
                """,
                (profile_id, title_id, dismiss_until, event_ts_str),
            )
            return True, False, None
        return False, False, None

    if etype == "DROPPED_EARLY":
        title_id = str(payload.get("title_id") or "")
        if not title_id:
            raise ValueError("Missing title_id for DROPPED_EARLY")
        await apply_title_event_delta(
            db, profile_id, title_id, -2.0, now=event_dt, half_life_days=half_life_days
        )
        await db.execute(
            """
            INSERT INTO profile_title_state (
                profile_id, title_id, watch_state, web_list_status, current_episode_id, updated_at
            ) VALUES (?, ?, 'DROPPED', 'DROPPED', NULL, ?)
            ON CONFLICT(profile_id, title_id) DO UPDATE SET
                watch_state = 'DROPPED',
                web_list_status = 'DROPPED',
                current_episode_id = NULL,
                updated_at = excluded.updated_at
            """,
            (profile_id, title_id, event_ts_str),
        )
        # Slightly lower confidence when user drops recommended content early
        await adjust_profile_confidence(db, profile_id, -0.05)
        return True, False, None

    if etype == "SURVEY_ANSWERED":
        title_id = str(payload.get("title_id") or "")
        trigger = str(payload.get("trigger") or "MOVIE_END")
        step1_choice = str(payload.get("step1_choice") or "SKIPPED")
        step2_reason = payload.get("step2_reason_code")
        auto_dismissed = bool(payload.get("auto_dismissed", False))
        explicit_studio = payload.get("studio_name")

        if not title_id:
            raise ValueError("Missing title_id for SURVEY_ANSWERED")
        if step1_choice not in ("LIKED", "DISLIKED", "SKIPPED"):
            raise ValueError(f"Invalid step1_choice '{step1_choice}'")
        if trigger not in ("MOVIE_END", "SEASON_END", "SERIES_END", "CURATOR_MARK"):
            trigger = "MOVIE_END"

        penalized_studio: str | None = None
        if step1_choice == "LIKED":
            await apply_title_event_delta(
                db, profile_id, title_id, 3.0, now=event_dt, half_life_days=half_life_days
            )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, user_rating, updated_at
                ) VALUES (?, ?, 'WATCHED', 'LIKED', ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    user_rating = 'LIKED',
                    updated_at = excluded.updated_at
                """,
                (profile_id, title_id, event_ts_str),
            )
            await adjust_profile_confidence(db, profile_id, 0.12, reset_survey_cooldown=True)
        elif step1_choice == "DISLIKED":
            # CRITICAL EXCEPTION: BAD_VOICEOVER must NOT penalize genre/topic tags!
            if step2_reason == "BAD_VOICEOVER":
                penalized_studio = await _penalize_voiceover_studio(
                    db, profile_id, title_id, explicit_studio, event_ts_str
                )
            else:
                await apply_title_event_delta(
                    db, profile_id, title_id, -3.5, now=event_dt, half_life_days=half_life_days
                )
            await db.execute(
                """
                INSERT INTO profile_title_state (
                    profile_id, title_id, watch_state, user_rating, updated_at
                ) VALUES (?, ?, 'WATCHED', 'DISLIKED', ?)
                ON CONFLICT(profile_id, title_id) DO UPDATE SET
                    user_rating = 'DISLIKED',
                    updated_at = excluded.updated_at
                """,
                (profile_id, title_id, event_ts_str),
            )
            await adjust_profile_confidence(db, profile_id, 0.10, reset_survey_cooldown=True)
        else:
            # SKIPPED resets cooldown without shifting taste weights
            await adjust_profile_confidence(db, profile_id, 0.02, reset_survey_cooldown=True)

        await db.execute(
            """
            INSERT INTO survey_responses (
                profile_id, title_id, trigger, step1_choice, step2_reason_code,
                studio_name, auto_dismissed, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                title_id,
                trigger,
                step1_choice,
                step2_reason,
                penalized_studio or explicit_studio,
                1 if auto_dismissed else 0,
                event_ts_str,
            ),
        )
        return True, False, None

    if etype == "TV_CHANNEL_WATCHED":
        channel_id = str(payload.get("channel_id") or "")
        watched_sec = max(0, int(payload.get("watched_sec", 0)))
        if not channel_id:
            raise ValueError("Missing channel_id for TV_CHANNEL_WATCHED")
        if watched_sec < 5:
            return False, False, None
        ch = await db.fetchone(
            "SELECT channel_id FROM tv_channels WHERE channel_id = ?",
            (channel_id,),
        )
        if ch is None:
            raise ValueError(f"Unknown channel_id '{channel_id}'")
        await db.execute(
            """
            INSERT INTO tv_channel_stats (
                profile_id, channel_id, total_watched_sec, watch_count, last_watched_at
            ) VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(profile_id, channel_id) DO UPDATE SET
                total_watched_sec = tv_channel_stats.total_watched_sec + excluded.total_watched_sec,
                watch_count = tv_channel_stats.watch_count + 1,
                last_watched_at = excluded.last_watched_at
            """,
            (profile_id, channel_id, watched_sec, event_ts_str),
        )
        return False, True, None

    if etype in ("PLAYBACK_RECOVERY", "PLAYBACK_ERROR"):
        title_id = payload.get("title_id")
        episode_id = payload.get("episode_id")
        reason_or_code = payload.get("reason") or payload.get("error_code")
        http_status = payload.get("http_status")
        attempt = payload.get("attempt")
        resolution_height = payload.get("resolution_height")

        await db.execute(
            """
            INSERT INTO playback_diagnostics (
                device_id, profile_id, event_type, title_id, episode_id,
                reason_or_code, http_status, attempt, resolution_height,
                payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                device_id,
                profile_id,
                etype,
                title_id,
                episode_id,
                reason_or_code,
                int(http_status) if http_status is not None else None,
                int(attempt) if attempt is not None else None,
                int(resolution_height) if resolution_height is not None else None,
                json.dumps(payload, ensure_ascii=False),
                event_ts_str,
            ),
        )
        if etype == "PLAYBACK_ERROR":
            beacon_bridge.notify(
                title="Playback error on TV",
                message=(
                    f"Device {device_id} failed on {title_id}/{episode_id}: "
                    f"{reason_or_code} (HTTP {http_status}, {resolution_height}p)"
                ),
                level="error",
            )
        return False, False, None

    return False, False, None


async def cleanup_expired_processed_events(
    db: Database, ttl_days: int = 30
) -> int:
    cutoff = to_iso_utc(utc_now() - timedelta(days=ttl_days))
    cur = await db.execute(
        "DELETE FROM processed_events WHERE processed_at < ?",
        (cutoff,),
    )
    return cur.rowcount if cur.rowcount is not None else 0
