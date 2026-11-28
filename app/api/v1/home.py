"""Home showcase (/api/v1/home with ETag/304) and Watched history (/api/v1/watched)."""
from __future__ import annotations

import json
from datetime import timedelta

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse

from app.core.config import default_remote_config
from app.core.etag import etag_matches, format_etag, not_modified_response
from app.core.security import DeviceContext, get_db, require_device_context
from app.core.time_utils import format_mmss, to_iso_utc, utc_now
from app.db.connection import Database
from app.schemas.tv_v1 import (
    ContinueWatchingItem,
    HomeRemoteConfig,
    HomeResponse,
    PinnedItem,
    WatchedItem,
    WatchedResponse,
)
from app.services.recommender import (
    build_home_shelves,
    decode_cursor,
    encode_cursor,
    get_allowed_kinds,
    get_profile_stop_filters,
    row_to_title_card,
)
from app.services.survey_policy import compute_survey_policy

router = APIRouter(prefix="/api/v1", tags=["home-v1"])

WATCHED_STATUS_LABELS = {
    "WATCHED": "Просмотрено",
    "WAITING_NEW_SEASON": "Ждём новый сезон",
    "NEW_EPISODE_AVAILABLE": "Вышла новая серия",
}


@router.get("/home", response_model=HomeResponse)
async def get_home(
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> Response:
    settings = request.app.state.settings
    now_dt = utc_now()
    now_str = to_iso_utc(now_dt)
    assert now_str is not None

    profile = ctx.profile
    profile_id = ctx.profile_id
    home_ver = int(profile.get("home_version") or 1)

    # Check active non-expired pin to fold pin_id into ETag so expired pins bust cache
    pin_row = await db.fetchone(
        """
        SELECT p.pin_id, p.badge_text, p.expires_at, t.*
        FROM pinned_items p
        JOIN titles t ON t.title_id = p.title_id
        WHERE p.profile_id = ? AND p.is_active = 1 AND p.expires_at > ?
        ORDER BY p.created_at DESC
        LIMIT 1
        """,
        (profile_id, now_str),
    )
    pin_tag = str(pin_row["pin_id"]) if pin_row is not None else "nopin"
    snapshot_version = f"v-{home_ver}-{pin_tag}"

    if etag_matches(request, snapshot_version):
        return not_modified_response(snapshot_version)

    # Build pinned_item
    pinned_item: PinnedItem | None = None
    if pin_row is not None:
        pin_dict = dict(pin_row)
        badge_text = str(pin_dict["badge_text"])
        pinned_item = PinnedItem(
            pin_id=str(pin_dict["pin_id"]),
            badge_text=badge_text,
            expires_at=str(pin_dict["expires_at"]),
            card=row_to_title_card(
                pin_dict, badge_type="CURATOR_PIN", badge_text=badge_text
            ),
        )

    # Build Continue Watching: fresh within 48h OR NEW_EPISODE_AVAILABLE
    allowed_kinds = get_allowed_kinds(profile)
    stop_filters = await get_profile_stop_filters(db, profile_id)
    fresh_cutoff = to_iso_utc(
        now_dt - timedelta(hours=settings.continue_watching_fresh_hours)
    )
    assert fresh_cutoff is not None

    cw_rows = await db.fetchall(
        """
        SELECT
            pts.watch_state,
            pts.current_episode_id,
            pts.new_episode_id,
            pts.updated_at AS state_updated_at,
            t.*
        FROM profile_title_state pts
        JOIN titles t ON t.title_id = pts.title_id
        WHERE pts.profile_id = ?
          AND (
              pts.watch_state = 'NEW_EPISODE_AVAILABLE'
              OR (pts.watch_state = 'IN_PROGRESS' AND pts.updated_at >= ?)
          )
        ORDER BY
            CASE pts.watch_state WHEN 'NEW_EPISODE_AVAILABLE' THEN 0 ELSE 1 END,
            pts.updated_at DESC
        LIMIT 12
        """,
        (profile_id, fresh_cutoff),
    )

    continue_watching: list[ContinueWatchingItem] = []
    cw_title_ids: set[str] = set()
    for raw in cw_rows:
        row = dict(raw)
        tid = str(row["title_id"])
        if str(row["content_kind"]) not in allowed_kinds:
            continue
        if stop_filters:
            stop_hit = await db.fetchone(
                """
                SELECT 1 FROM title_tags
                WHERE title_id = ? AND tag_type = 'STOP_FLAG'
                  AND tag_code IN ({})
                LIMIT 1
                """.format(",".join("?" for _ in stop_filters)),
                (tid, *stop_filters),
            )
            if stop_hit is not None:
                continue

        is_new_ep = str(row["watch_state"]) == "NEW_EPISODE_AVAILABLE"
        target_ep_id = (
            row["new_episode_id"] if is_new_ep and row["new_episode_id"] else row["current_episode_id"]
        )
        ep_row = None
        if target_ep_id:
            ep_row = await db.fetchone(
                "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
                (tid, str(target_ep_id)),
            )
        if ep_row is None:
            ep_row = await db.fetchone(
                "SELECT * FROM episodes WHERE title_id = ? ORDER BY season_number ASC, episode_number ASC LIMIT 1",
                (tid,),
            )
        if ep_row is None:
            continue

        ep_id = str(ep_row["episode_id"])
        prog_row = await db.fetchone(
            """
            SELECT position_sec, duration_sec, updated_at
            FROM watch_progress
            WHERE profile_id = ? AND title_id = ? AND episode_id = ?
            """,
            (profile_id, tid, ep_id),
        )
        pos_sec = int(prog_row["position_sec"]) if (prog_row and not is_new_ep) else 0
        dur_sec = int(
            (prog_row["duration_sec"] if prog_row and prog_row["duration_sec"] else ep_row["duration_sec"])
            or 0
        )
        pct = min(100, int((pos_sec / dur_sec) * 100)) if dur_sec > 0 else 0
        season_num = int(ep_row["season_number"])
        ep_num = int(ep_row["episode_number"])
        is_movie = str(row["type"]) == "MOVIE"

        ep_label = "Фильм" if is_movie else f"Сезон {season_num} • Серия {ep_num}"
        if is_new_ep:
            cta_label = "Смотреть новую серию"
            badge_type = "NEW_EPISODE"
            badge_text = "Новая серия"
        elif pos_sec > 0:
            cta_label = f"Продолжить с {format_mmss(pos_sec)}"
            badge_type = "NONE"
            badge_text = None
        else:
            cta_label = "Смотреть" if is_movie else "Смотреть серию"
            badge_type = "NONE"
            badge_text = None

        updated_at = (
            str(prog_row["updated_at"])
            if (prog_row and not is_new_ep)
            else str(row["state_updated_at"])
        )
        continue_watching.append(
            ContinueWatchingItem(
                title_id=tid,
                type=str(row["type"]),  # type: ignore[arg-type]
                title=str(row["title"]),
                year=int(row["year"]),
                poster_url=row["poster_url"] or None,
                backdrop_url=row["backdrop_url"] or None,
                episode_id=ep_id,
                season_number=season_num,
                episode_number=ep_num,
                episode_label=ep_label,
                position_sec=pos_sec,
                duration_sec=dur_sec,
                progress_percent=pct,
                cta_label=cta_label,
                badge_type=badge_type,
                badge_text=badge_text,
                updated_at=updated_at,
            )
        )
        cw_title_ids.add(tid)

    # Dynamic shelves (2-3 shelves, 5-7 items each, excluding continue_watching & watched & stop-topics)
    shelves = await build_home_shelves(
        db,
        profile,
        exclude_title_ids=cw_title_ids,
        now=now_dt,
        half_life_days=settings.decay_half_life_days,
    )

    watched_row = await db.fetchone(
        """
        SELECT COUNT(*) AS cnt
        FROM profile_title_state
        WHERE profile_id = ?
          AND watch_state IN ('WATCHED', 'WAITING_NEW_SEASON', 'NEW_EPISODE_AVAILABLE')
        """,
        (profile_id,),
    )
    watched_count = int(watched_row["cnt"]) if watched_row else 0

    try:
        raw_rc = json.loads(str(profile.get("remote_config_json") or "{}"))
    except Exception:
        raw_rc = default_remote_config()

    home_payload = HomeResponse(
        snapshot_version=snapshot_version,
        server_time=now_str,
        onboarding_required=not bool(profile.get("onboarding_completed")),
        remote_config=HomeRemoteConfig(
            completion_threshold_percent=int(raw_rc.get("completion_threshold_percent", 93)),
            binge_prompt_before_end_sec=int(raw_rc.get("binge_prompt_before_end_sec", 35)),
            binge_countdown_sec=int(raw_rc.get("binge_countdown_sec", 10)),
            binge_max_unattended_episodes=int(raw_rc.get("binge_max_unattended_episodes", 3)),
        ),
        pinned_item=pinned_item,
        continue_watching=continue_watching,
        shelves=shelves,
        watched_count=watched_count,
        survey_policy=compute_survey_policy(float(profile.get("profile_confidence") or 0.15)),
    )

    return JSONResponse(
        content=home_payload.model_dump(mode="json"),
        headers={
            "ETag": format_etag(snapshot_version),
            "Cache-Control": "private, must-revalidate",
        },
    )


@router.get("/watched", response_model=WatchedResponse)
async def get_watched(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> WatchedResponse:
    offset = decode_cursor(cursor)
    rows = await db.fetchall(
        """
        SELECT
            pts.watch_state,
            pts.completed_at,
            pts.updated_at,
            pts.user_rating,
            t.title_id,
            t.type,
            t.title,
            t.year,
            t.poster_url
        FROM profile_title_state pts
        JOIN titles t ON t.title_id = pts.title_id
        WHERE pts.profile_id = ?
          AND pts.watch_state IN ('WATCHED', 'WAITING_NEW_SEASON', 'NEW_EPISODE_AVAILABLE')
        ORDER BY COALESCE(pts.completed_at, pts.updated_at) DESC, t.title_id ASC
        LIMIT ? OFFSET ?
        """,
        (ctx.profile_id, limit + 1, offset),
    )

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [
        WatchedItem(
            title_id=str(r["title_id"]),
            type=str(r["type"]),  # type: ignore[arg-type]
            title=str(r["title"]),
            year=int(r["year"]),
            poster_url=r["poster_url"] or None,
            watched_status=str(r["watch_state"]),  # type: ignore[arg-type]
            status_label=WATCHED_STATUS_LABELS.get(str(r["watch_state"]), "Просмотрено"),
            completed_at=str(r["completed_at"] or r["updated_at"]),
            user_rating=r["user_rating"],
            can_rewatch=True,
        )
        for r in page_rows
    ]
    next_cursor = encode_cursor(offset + limit) if has_more else None
    return WatchedResponse(items=items, next_cursor=next_cursor, has_more=has_more)
