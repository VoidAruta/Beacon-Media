"""Title detail (/api/v1/titles/{title_id}) and season episodes endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.errors import ApiError
from app.core.security import DeviceContext, get_db, require_device_context
from app.core.time_utils import format_mmss
from app.db.connection import Database
from app.schemas.tv_v1 import (
    EpisodeItem,
    PrimaryAction,
    SeasonEpisodesResponse,
    SeasonSummary,
    TitleDetailResponse,
)
from app.services.catalog_sync import materialize_title_if_needed
from app.services.survey_policy import compute_survey_override

router = APIRouter(prefix="/api/v1", tags=["titles-v1"])


@router.get("/titles/{title_id}", response_model=TitleDetailResponse)
async def get_title_detail(
    title_id: str,
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> TitleDetailResponse:
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        title_id,
    )
    resolved_tid = mat_id or title_id
    title_row = await db.fetchone(
        "SELECT * FROM titles WHERE title_id = ?",
        (resolved_tid,),
    )
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Title '{title_id}' not found")
    title_id = resolved_tid

    t = dict(title_row)
    is_movie = str(t["type"]) == "MOVIE"

    state_row = await db.fetchone(
        "SELECT * FROM profile_title_state WHERE profile_id = ? AND title_id = ?",
        (ctx.profile_id, title_id),
    )
    watch_state = str(state_row["watch_state"]) if state_row is not None else "UNWATCHED"

    ep_rows = await db.fetchall(
        """
        SELECT *
        FROM episodes
        WHERE title_id = ?
        ORDER BY season_number ASC, episode_number ASC
        """,
        (title_id,),
    )
    prog_rows = await db.fetchall(
        """
        SELECT episode_id, position_sec, duration_sec, is_completed
        FROM watch_progress
        WHERE profile_id = ? AND title_id = ?
        """,
        (ctx.profile_id, title_id),
    )
    prog_by_ep = {str(r["episode_id"]): dict(r) for r in prog_rows}

    seasons: list[SeasonSummary] = []
    if is_movie:
        movie_ep_id = f"ep_{title_id}_movie"
        ep_dict = dict(ep_rows[0]) if ep_rows else None
        dur_sec = int(ep_dict["duration_sec"]) if ep_dict else int(t["duration_minutes"]) * 60
        prog = prog_by_ep.get(movie_ep_id)
        pos_sec = int(prog["position_sec"]) if prog else 0
        is_completed = (bool(prog["is_completed"]) if prog else False) or watch_state == "WATCHED"

        if is_completed:
            primary_action = PrimaryAction(
                mode="REWATCH",
                button_label="Смотреть заново",
                sub_label="Фильм просмотрен",
                episode_id=movie_ep_id,
                season_number=0,
                episode_number=0,
                position_sec=0,
                duration_sec=dur_sec,
            )
        elif pos_sec > 0:
            mmss = format_mmss(pos_sec)
            primary_action = PrimaryAction(
                mode="CONTINUE",
                button_label=f"Продолжить с {mmss}",
                sub_label=f"Остановились на {mmss}",
                episode_id=movie_ep_id,
                season_number=0,
                episode_number=0,
                position_sec=pos_sec,
                duration_sec=dur_sec,
            )
        else:
            primary_action = PrimaryAction(
                mode="PLAY",
                button_label="Смотреть",
                sub_label=None,
                episode_id=movie_ep_id,
                season_number=0,
                episode_number=0,
                position_sec=0,
                duration_sec=dur_sec,
            )
        duration_label = f"{int(t['duration_minutes'])} мин"
    else:
        if not ep_rows:
            raise ApiError(404, "EPISODES_NOT_FOUND", f"No episodes found for title '{title_id}'")

        # Group seasons
        by_season: dict[int, list[dict]] = {}
        for er in ep_rows:
            ed = dict(er)
            s_num = int(ed["season_number"])
            by_season.setdefault(s_num, []).append(ed)

        for s_num in sorted(by_season.keys()):
            eps_in_s = by_season[s_num]
            watched_in_s = sum(
                1
                for e in eps_in_s
                if bool((prog_by_ep.get(str(e["episode_id"])) or {}).get("is_completed"))
            )
            seasons.append(
                SeasonSummary(
                    season_number=s_num,
                    label=f"Сезон {s_num}",
                    episodes_count=len(eps_in_s),
                    is_watched=(watched_in_s == len(eps_in_s) and len(eps_in_s) > 0),
                )
            )

        # Pick active episode for primary_action
        target_ep: dict | None = None
        if state_row is not None:
            preferred_ep_id = state_row["new_episode_id"] or state_row["current_episode_id"]
            if preferred_ep_id:
                for er in ep_rows:
                    if str(er["episode_id"]) == str(preferred_ep_id):
                        target_ep = dict(er)
                        break

        if target_ep is None:
            # First unwatched episode
            for er in ep_rows:
                prog = prog_by_ep.get(str(er["episode_id"]))
                if not prog or not bool(prog["is_completed"]):
                    target_ep = dict(er)
                    break

        if target_ep is None or watch_state in ("WATCHED", "WAITING_NEW_SEASON"):
            first_ep = dict(ep_rows[0])
            primary_action = PrimaryAction(
                mode="REWATCH",
                button_label="Смотреть заново",
                sub_label=f"Сезон {int(first_ep['season_number'])}, Серия {int(first_ep['episode_number'])}",
                episode_id=str(first_ep["episode_id"]),
                season_number=int(first_ep["season_number"]),
                episode_number=int(first_ep["episode_number"]),
                position_sec=0,
                duration_sec=int(first_ep["duration_sec"] or 0),
            )
        else:
            ep_id = str(target_ep["episode_id"])
            s_num = int(target_ep["season_number"])
            e_num = int(target_ep["episode_number"])
            prog = prog_by_ep.get(ep_id)
            pos_sec = int(prog["position_sec"]) if (prog and not bool(prog["is_completed"])) else 0
            dur_sec = int(target_ep["duration_sec"] or 0)

            if watch_state == "NEW_EPISODE_AVAILABLE":
                primary_action = PrimaryAction(
                    mode="PLAY",
                    button_label=f"Смотреть новую серию: С{s_num} • С{e_num}",
                    sub_label=f"Сезон {s_num}, Серия {e_num}",
                    episode_id=ep_id,
                    season_number=s_num,
                    episode_number=e_num,
                    position_sec=0,
                    duration_sec=dur_sec,
                )
            elif pos_sec > 0 or watch_state == "IN_PROGRESS":
                sub_label = f"Остановились на {format_mmss(pos_sec)}" if pos_sec > 0 else "С начала серии"
                primary_action = PrimaryAction(
                    mode="CONTINUE",
                    button_label=f"Продолжить: Сезон {s_num}, Серия {e_num}",
                    sub_label=sub_label,
                    episode_id=ep_id,
                    season_number=s_num,
                    episode_number=e_num,
                    position_sec=pos_sec,
                    duration_sec=dur_sec,
                )
            else:
                primary_action = PrimaryAction(
                    mode="PLAY",
                    button_label=f"Смотреть: Сезон {s_num}, Серия {e_num}",
                    sub_label=None,
                    episode_id=ep_id,
                    season_number=s_num,
                    episode_number=e_num,
                    position_sec=0,
                    duration_sec=dur_sec,
                )
        duration_label = f"Серия ~{int(t['duration_minutes'])} мин"

    survey_override = compute_survey_override(
        float(ctx.profile.get("profile_confidence") or 0.15),
        int(ctx.profile.get("completed_since_last_survey") or 0),
    )

    return TitleDetailResponse(
        title_id=title_id,
        type=str(t["type"]),  # type: ignore[arg-type]
        title=str(t["title"]),
        year=int(t["year"]),
        duration_label=duration_label,
        country_label=str(t["country_label"]),
        genres_label=str(t["genres_label"]),
        rating_label=f"{float(t['rating']):.1f}",
        short_description=str(t["short_description"]),
        poster_url=t["poster_url"] or None,
        backdrop_url=t["backdrop_url"] or None,
        series_status=str(t["series_status"]),
        watch_state=watch_state,
        primary_action=primary_action,
        seasons=seasons,
        survey_override=survey_override,
    )


@router.get(
    "/titles/{title_id}/seasons/{season_number}/episodes",
    response_model=SeasonEpisodesResponse,
)
async def get_season_episodes(
    title_id: str,
    season_number: int,
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> SeasonEpisodesResponse:
    mat_id = await materialize_title_if_needed(
        db,
        request.app.state.provider_registry,
        request.app.state.image_cache,
        getattr(request.app.state, "transient_catalog", None),
        title_id,
    )
    title_id = mat_id or title_id
    title_row = await db.fetchone(
        "SELECT title_id, seasons_count FROM titles WHERE title_id = ?",
        (title_id,),
    )
    if title_row is None:
        raise ApiError(404, "TITLE_NOT_FOUND", f"Title '{title_id}' not found")

    ep_rows = await db.fetchall(
        """
        SELECT *
        FROM episodes
        WHERE title_id = ? AND season_number = ?
        ORDER BY episode_number ASC
        """,
        (title_id, season_number),
    )
    if not ep_rows:
        raise ApiError(
            404,
            "SEASON_NOT_FOUND",
            f"Season {season_number} not found for title '{title_id}'",
        )

    prog_rows = await db.fetchall(
        """
        SELECT episode_id, position_sec, is_completed
        FROM watch_progress
        WHERE profile_id = ? AND title_id = ? AND season_number = ?
        """,
        (ctx.profile_id, title_id, season_number),
    )
    prog_by_ep = {str(r["episode_id"]): dict(r) for r in prog_rows}

    episodes: list[EpisodeItem] = []
    for r in ep_rows:
        ep_id = str(r["episode_id"])
        prog = prog_by_ep.get(ep_id)
        is_watched = bool(prog["is_completed"]) if prog else False
        pos_sec = int(prog["position_sec"]) if prog else 0
        episodes.append(
            EpisodeItem(
                episode_id=ep_id,
                season_number=int(r["season_number"]),
                episode_number=int(r["episode_number"]),
                title=str(r["title"]),
                subtitle=r["subtitle"] or None,
                duration_sec=int(r["duration_sec"] or 0),
                position_sec=pos_sec,
                is_watched=is_watched,
                credits_start_sec=(
                    int(r["credits_start_sec"])
                    if r["credits_start_sec"] is not None
                    else None
                ),
            )
        )

    total_row = await db.fetchone(
        "SELECT COUNT(DISTINCT season_number) AS cnt FROM episodes WHERE title_id = ? AND season_number > 0",
        (title_id,),
    )
    total_seasons = int(total_row["cnt"]) if total_row else int(title_row["seasons_count"])

    return SeasonEpisodesResponse(
        title_id=title_id,
        season_number=season_number,
        total_seasons=total_seasons,
        episodes=episodes,
    )
