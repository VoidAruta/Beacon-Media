"""Playback resolution service: direct-link default, mixed-codec proxy fallback, multi-source waterfall & auto torrent fallback."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import secrets
from typing import Any, Mapping
from urllib.parse import urlparse

import httpx

from app.core.config import Settings
from app.core.errors import ApiError
from app.core.proxy_router import resolve_source_proxy_policy
from app.core.time_utils import to_iso_utc, utc_now
from app.db.connection import Database
from app.media.stream_proxy import (
    _is_variant_ms_omx_compatible,
    ATTR_PAIR_RE,
    HlsVariant,
    is_master_playlist,
)
from app.providers.base import (
    IncompatibleCodecError,
    PlaybackContextDTO,
    ProviderError,
    ResolvedStreamDTO,
    has_russian_audio_marker,
    is_future_air_date,
    is_tv_incompatible_release,
    release_episode_sort_key,
    released_episodes_count_sql,
    utc_today_iso,
)
from app.providers.metadata_catalog import (
    get_title_external_ids,
    upsert_title_external_ids,
)
from app.providers.registry import ProviderRegistry
from app.schemas.tv_v1 import (
    NextEpisodeInfo,
    PlaybackResolveRequest,
    PlaybackResolveResponse,
)

logger = logging.getLogger("beacon.playback")


def _clamp_height(
    requested: int,
    cap_max_h: str | None,
    *,
    ui_mode: str = "web_full",
) -> int:
    cap = int(requested or 1080)
    if ui_mode == "senior_tv":
        cap = min(cap, 1080)
    if cap_max_h:
        try:
            cap = min(cap, int(cap_max_h))
        except ValueError:
            pass
    if cap <= 360:
        return 360
    if cap <= 480:
        return 480
    if cap <= 720:
        return 720
    if cap <= 1080:
        return 1080
    return 2160


async def _ordered_voiceovers_for_profile(
    db: Database,
    profile_id: str,
    content_kind: str,
    available_audio_json: str,
) -> list[str]:
    """Order available studios by profile preference, pushing BAD_VOICEOVER-penalized ones last."""
    try:
        tracks = json.loads(available_audio_json)
    except Exception:
        tracks = []

    pref_rows = await db.fetchall(
        """
        SELECT studio_name, priority_score
        FROM profile_voiceover_prefs
        WHERE profile_id = ? AND content_kind IN (?, 'ALL')
        ORDER BY priority_score DESC, updated_at DESC
        """,
        (profile_id, content_kind),
    )
    scores: dict[str, float] = {}
    for pr in pref_rows:
        sname = str(pr["studio_name"])
        scores[sname] = scores.get(sname, 0.0) + float(pr["priority_score"])

    if not isinstance(tracks, list) or not tracks:
        return [s for s, _sc in sorted(scores.items(), key=lambda x: -x[1])]

    scored_studios: list[tuple[float, int, str]] = []
    for idx, track in enumerate(tracks):
        sname = str(track.get("studio_name") or "")
        if not sname:
            continue
        audio_type = str(track.get("audio_type") or "DUB")
        type_bonus = 0.2 if audio_type in ("DUB", "ORIGINAL") else -0.5
        scored_studios.append((scores.get(sname, 0.0) + type_bonus, -idx, sname))

    scored_studios.sort(key=lambda x: (-x[0], -x[1]))
    ordered = [s for _sc, _neg_idx, s in scored_studios]
    for sname in scores:
        if sname not in ordered and scores[sname] > 0:
            ordered.insert(0, sname)
    return ordered


def _parse_config_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _inspect_master_variants(master_text: str) -> list[HlsVariant]:
    lines = [line.strip() for line in master_text.splitlines()]
    variants: list[HlsVariant] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs: dict[str, str] = {}
            for m in ATTR_PAIR_RE.finditer(line[len("#EXT-X-STREAM-INF:") :]):
                attrs[m.group(1).upper()] = (
                    m.group(3) if m.group(3) is not None else m.group(4)
                ).strip()
            width = height = None
            res = attrs.get("RESOLUTION", "")
            if "x" in res.lower():
                try:
                    w_s, h_s = res.lower().split("x", 1)
                    width, height = int(w_s), int(h_s)
                except ValueError:
                    pass
            variants.append(
                HlsVariant(
                    url="",
                    bandwidth=int(attrs.get("BANDWIDTH", "0") or 0)
                    if str(attrs.get("BANDWIDTH", "0")).isdigit()
                    else 0,
                    width=width,
                    height=height,
                    codecs=attrs.get("CODECS", ""),
                    frame_rate=None,
                    video_range=attrs.get("VIDEO-RANGE", ""),
                )
            )
        idx += 1
    return variants


async def find_adjacent_episodes(
    db: Database,
    title_id: str,
    season_number: int,
    episode_number: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return deduplicated (prev_ep, next_ep) sorted by release order (season 0 specials last)."""
    rows = await db.fetchall(
        """
        SELECT episode_id, season_number, episode_number, title, air_date
        FROM episodes
        WHERE title_id = ?
        """,
        (title_id,),
    )
    today_iso = utc_today_iso()
    cur_key = (int(season_number), int(episode_number))
    by_se: dict[tuple[int, int], dict[str, Any]] = {}
    for raw in rows:
        s_val = int(raw["season_number"])
        e_val = int(raw["episode_number"])
        se_key = (s_val, e_val)
        air_raw = raw["air_date"] if "air_date" in raw.keys() else None
        if se_key != cur_key and is_future_air_date(str(air_raw) if air_raw else None, today_iso=today_iso):
            continue
        item = {
            "episode_id": str(raw["episode_id"]),
            "season_number": s_val,
            "episode_number": e_val,
            "title": str(raw["title"] or f"Серия {e_val}"),
        }
        prev_best = by_se.get(se_key)
        canonical_id = f"ep_{title_id}_s{s_val:02d}_e{e_val:02d}"
        if prev_best is None or item["episode_id"] == canonical_id:
            by_se[se_key] = item

    ordered = [
        by_se[k]
        for k in sorted(by_se.keys(), key=lambda se: release_episode_sort_key(se[0], se[1]))
    ]
    idx = next((i for i, ep in enumerate(ordered) if (ep["season_number"], ep["episode_number"]) == cur_key), -1)
    if idx < 0:
        return None, None
    prev_ep = ordered[idx - 1] if idx > 0 else None
    next_ep = ordered[idx + 1] if idx + 1 < len(ordered) else None
    return prev_ep, next_ep


async def _evaluate_hls_codec_need(
    http_client: httpx.AsyncClient | None,
    candidate: ResolvedStreamDTO,
    *,
    require_tv_compat: bool,
    max_height: int,
) -> ResolvedStreamDTO:
    """Only engage /proxy/hls/... if upstream is a mixed-codec master playlist (HEVC/4K + AVC).

    If the master contains ONLY incompatible HEVC/AV1/4K streams for TV, raise IncompatibleCodecError
    so the waterfall advances to the next provider.
    """
    if candidate.needs_codec_filter:
        candidate.use_proxy = True
        return candidate
    if not require_tv_compat or candidate.use_proxy or candidate.format != "HLS":
        return candidate
    if http_client is None:
        return candidate

    path_low = urlparse(candidate.upstream_url).path.lower()
    if "master" not in path_low:
        return candidate

    try:
        resp = await http_client.get(
            candidate.upstream_url,
            headers=candidate.http_headers,
            timeout=2.5,
        )
        if resp.status_code != 200 or not is_master_playlist(resp.text):
            return candidate
        variants = _inspect_master_variants(resp.text)
        if not variants:
            return candidate
        compat = [v for v in variants if _is_variant_ms_omx_compatible(v)]
        if not compat:
            raise IncompatibleCodecError(
                "Master playlist contains only HEVC/4K/HDR variants incompatible with TV"
            )
        has_forbidden = len(compat) < len(variants)
        exceeds_height = any(
            v.height is not None and v.height > max_height for v in compat
        )
        if has_forbidden or exceeds_height:
            candidate.needs_codec_filter = True
            candidate.use_proxy = True
        else:
            candidate.use_proxy = False
    except IncompatibleCodecError:
        raise
    except Exception:
        # Non-fatal when CDN manifest isn't directly reachable from resolver host
        return candidate
    return candidate


def _format_playback_urls(
    stream_id: str,
    *,
    use_proxy: bool,
    resolution_height: int,
    upstream_url: str,
    fallback_upstream_url: str | None,
    upstream_headers: dict[str, str],
) -> tuple[str, str | None, dict[str, str]]:
    if use_proxy:
        stream_url = f"/proxy/hls/{stream_id}/{resolution_height}p.m3u8"
        fallback_h = 720 if resolution_height > 720 else 480
        fallback_url = (
            f"/proxy/hls/{stream_id}/{fallback_h}p.m3u8"
            if fallback_upstream_url
            else None
        )
        client_headers = {"User-Agent": "BeaconTV/1.0"}
        return stream_url, fallback_url, client_headers

    client_headers = dict(upstream_headers or {})
    client_headers.setdefault("User-Agent", "BeaconMedia/1.0")
    return upstream_url, fallback_upstream_url, client_headers


def _score_torrent_item(
    item: dict[str, Any],
    *,
    preferred_voiceovers: list[str],
    target_height: int,
    prefer_orig_no_subs: bool,
) -> tuple[int, int, int, int, int]:
    seeders = int(item.get("seeders") or 0)
    alive_flag = 1 if seeders > 0 else 0
    h = int(item.get("resolution_height") or 720)
    audio_tags = [str(t) for t in (item.get("audio_tags") or [])]
    blob = f"{item.get('title') or ''} {' '.join(audio_tags)} {item.get('tracker') or ''}".casefold()

    voice_score = 0
    for idx, pv in enumerate(preferred_voiceovers):
        if pv and pv.casefold() in blob:
            voice_score = 100 + max(0, len(preferred_voiceovers) - idx)
            break
    if voice_score == 0:
        if prefer_orig_no_subs and bool(item.get("is_raw_original")):
            voice_score = 80
        elif not prefer_orig_no_subs and has_russian_audio_marker(blob):
            voice_score = 50

    if target_height <= 720:
        res_rank = 4 if h == 720 else (3 if h == 480 else (2 if h == 1080 else 1))
    else:
        res_rank = 4 if h == 1080 else (3 if h == 720 else (2 if h == 2160 else 1))

    return (alive_flag, voice_score, res_rank, min(seeders, 5000), h)


def _build_torrent_quality_variants(
    scored_items: list[dict[str, Any]],
    *,
    active_hash: str | None,
    season: int | None,
    episode: int | None,
) -> list[dict[str, Any]]:
    by_height: dict[int, dict[str, Any]] = {}
    for it in scored_items:
        if int(it.get("seeders") or 0) <= 0:
            continue
        h = int(it.get("resolution_height") or 720)
        if h not in (2160, 1080, 720, 480):
            h = 2160 if h >= 2160 else (1080 if h >= 1080 else (720 if h >= 720 else 480))
        if h not in by_height:
            by_height[h] = it
        if len(by_height) >= 4:
            break

    variants: list[dict[str, Any]] = []
    for h in sorted(by_height.keys(), reverse=True):
        cand = by_height[h]
        ih = str(cand.get("info_hash") or "").strip().lower()
        link = str(cand.get("link") or cand.get("magnet") or cand.get("torrent_url") or "").strip()
        if not link:
            continue
        audio_tags = [str(t) for t in (cand.get("audio_tags") or []) if str(t).strip()]
        label = "4K (2160p)" if h >= 2160 else f"{h}p"
        variants.append(
            {
                "label": label,
                "quality": str(cand.get("quality") or label),
                "resolution_height": h,
                "height": h,
                "info_hash": ih or None,
                "magnet": cand.get("magnet"),
                "link": link,
                "file_idx": cand.get("file_idx"),
                "seeders": int(cand.get("seeders") or 0),
                "size_label": str(cand.get("size_label") or ""),
                "audio_label": ", ".join(audio_tags[:2]) or str(cand.get("tracker") or cand.get("source_name") or "Torrent"),
                "source_name": str(cand.get("source_name") or ""),
                "title": str(cand.get("title") or ""),
                "season": season,
                "episode": episode,
                "is_active": bool(active_hash and ih and ih == active_hash),
            }
        )
    return variants


async def _try_auto_torrent_fallback(
    db: Database,
    registry: ProviderRegistry,
    *,
    title_row: Mapping[str, Any],
    ep_row: Mapping[str, Any],
    ui_mode: str,
    require_tv_compat: bool,
    effective_height: int,
    studios: list[str],
    prefer_anime_orig: bool,
) -> dict[str, Any] | None:
    """When direct HTTP extractors fail, search live torrents and start best match via TorrServer."""
    from app.services.torrserver import (
        TorrentResolverService,
        get_torrserver_config,
        resolve_torrent_with_torrserver,
    )

    ts_cfg = await get_torrserver_config(db)
    ts_url = str(ts_cfg.get("url") or "").strip()
    if not ts_url:
        return None

    is_series = str(title_row["type"] or "") != "MOVIE"
    season_num = int(ep_row["season_number"] or 1) if is_series else None
    ep_num = int(ep_row["episode_number"] or 1) if is_series else None

    try:
        search_res = await TorrentResolverService.search_for_title(
            db,
            registry,
            title_row=dict(title_row),
            season=season_num,
            episode=ep_num,
            timeout_sec=10.0,
            limit=40,
        )
    except Exception as exc:
        logger.warning("Auto-torrent fallback search failed for %s: %s", title_row["title_id"], exc)
        return None

    raw_items = [it for it in (search_res.get("items") or []) if isinstance(it, dict)]
    live_items = [it for it in raw_items if int(it.get("seeders") or 0) > 0]
    if not live_items:
        return None

    pool = live_items
    if require_tv_compat:
        compat_pool = [
            it
            for it in live_items
            if not is_tv_incompatible_release(str(it.get("title") or ""), max_height=effective_height)
            and int(it.get("resolution_height") or 720) <= effective_height
        ]
        if compat_pool:
            pool = compat_pool

    scored_items = sorted(
        pool,
        key=lambda it: _score_torrent_item(
            it,
            preferred_voiceovers=studios,
            target_height=effective_height,
            prefer_orig_no_subs=prefer_anime_orig,
        ),
        reverse=True,
    )

    resolved_ts: dict[str, Any] | None = None
    chosen_item: dict[str, Any] | None = None
    for cand in scored_items[:2]:
        link = str(cand.get("link") or cand.get("magnet") or cand.get("torrent_url") or "").strip()
        if not link:
            continue
        try:
            resolved_ts = await resolve_torrent_with_torrserver(
                db,
                link=link,
                title=str(cand.get("title") or title_row["title"]),
                poster=title_row["poster_url"] if "poster_url" in title_row.keys() else None,
                season=season_num,
                episode=ep_num,
                file_idx=cand.get("file_idx"),
                http_client=getattr(registry, "http_client", None),
                probe_duration=True,
            )
            chosen_item = cand
            break
        except Exception as exc:
            logger.warning("Auto-torrent TorrServer resolve failed for %s: %s", link[:60], exc)
            continue

    if resolved_ts is None or chosen_item is None:
        return None

    active_hash = str(resolved_ts.get("info_hash") or "").strip().lower() or None
    parsed_host = (urlparse(ts_url).hostname or "").strip().lower()
    is_local_ts = parsed_host in ("127.0.0.1", "localhost", "::1")
    is_mkv = bool(resolved_ts.get("is_mkv"))
    ffmpeg_ok = bool(resolved_ts.get("ffmpeg_available"))
    cfg_prefer_remux = bool(ts_cfg.get("prefer_remux_for_mkv", False))

    # ARM64 rule: never force FFmpeg remux by default for MKV in web_full;
    # primary URL is direct /api/web/v1/torrents/stream unless prefer_remux_for_mkv is enabled.
    if is_mkv and ffmpeg_ok and cfg_prefer_remux and resolved_ts.get("remux_url"):
        play_url = str(resolved_ts["remux_url"])
        fallback_play_url = str(resolved_ts["proxy_stream_url"])
        fmt_out = "MP4"
    elif ui_mode == "web_full" and resolved_ts.get("proxy_stream_url"):
        play_url = str(resolved_ts["proxy_stream_url"])
        fallback_play_url = None
        fmt_out = "MP4"
    elif is_local_ts and resolved_ts.get("proxy_stream_url"):
        play_url = str(resolved_ts["proxy_stream_url"])
        fallback_play_url = None
        fmt_out = "MP4"
    else:
        play_url = str(resolved_ts["stream_url"])
        fallback_play_url = str(resolved_ts["proxy_stream_url"])
        fmt_out = "MP4"

    tags = [str(t) for t in (chosen_item.get("audio_tags") or []) if str(t).strip()]
    studio_label = ", ".join(tags[:2]) or str(chosen_item.get("tracker") or chosen_item.get("source_name") or "Torrent")
    res_height = int(chosen_item.get("resolution_height") or effective_height)
    quality_variants = _build_torrent_quality_variants(
        scored_items,
        active_hash=active_hash,
        season=season_num,
        episode=ep_num,
    )

    dto = ResolvedStreamDTO(
        upstream_url=play_url,
        fallback_upstream_url=fallback_play_url,
        format=fmt_out,  # type: ignore[arg-type]
        resolution_height=res_height,
        audio_label=studio_label,
        studio_name=studio_label,
        audio_type="ORIGINAL" if bool(chosen_item.get("is_raw_original")) else "DUB",
        http_headers={},
        use_proxy=False,
    )
    return {
        "dto": dto,
        "winning_source_id": str(chosen_item.get("source_id") or "torrserver"),
        "stream_url": play_url,
        "fallback_url": fallback_play_url,
        "duration_sec": int(resolved_ts.get("duration_sec") or 0),
        "quality_variants": quality_variants,
        "alternative_streams": quality_variants,
    }


class PlaybackService:
    """Resolves media streams directly with mixed-codec proxy fallback, multi-source waterfall & cache prefetch."""

    @staticmethod
    async def resolve_stream_chain(
        db: Database,
        registry: ProviderRegistry,
        settings: Settings,
        *,
        profile_id: str,
        title_id: str,
        episode_id: str,
        max_height: int,
        capabilities: dict[str, str] | None = None,
        preferred_voiceovers: list[str] | None = None,
        force_refresh: bool = False,
        bypass_offline_cache: bool = False,
        variant_pool_cache: Any = None,
        variant_id: str | None = None,
        studio_key: str | None = None,
        audio_type: str | None = None,
        preferred_transport: str | None = None,
        preferred_source_id: str | None = None,
        preferred_info_hash: str | None = None,
        include_torrents: bool | None = None,
        prefer_remux: bool = False,
    ) -> dict[str, Any]:
        caps = capabilities or {}
        title_row = await db.fetchone(
            """
            SELECT t.*, s.provider_key AS owner_provider_key
            FROM titles t
            JOIN sources s ON s.source_id = t.source_id
            WHERE t.title_id = ?
            """,
            (title_id,),
        )
        if title_row is None:
            raise ApiError(404, "TITLE_NOT_FOUND", f"Title '{title_id}' not found")

        ep_row = await db.fetchone(
            "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
            (title_id, episode_id),
        )
        if ep_row is None:
            raise ApiError(
                404,
                "EPISODE_NOT_FOUND",
                f"Episode '{episode_id}' not found for title '{title_id}'",
            )

        prof_row = await db.fetchone(
            "SELECT ui_mode, prefer_anime_original_no_subs FROM profiles WHERE profile_id = ?",
            (profile_id,),
        )
        ui_mode = (
            str(prof_row["ui_mode"])
            if prof_row is not None and prof_row["ui_mode"] in ("senior_tv", "web_full")
            else "senior_tv"
        )
        prefer_anime_orig = bool(
            prof_row is not None
            and "prefer_anime_original_no_subs" in prof_row.keys()
            and int(prof_row["prefer_anime_original_no_subs"] or 0) == 1
        )

        effective_height = _clamp_height(max_height, caps.get("max_h"), ui_mode=ui_mode)
        require_tv_compat = (ui_mode == "senior_tv") or (
            "avc" in str(caps.get("codec", "")).lower()
        )
        studios = (
            list(preferred_voiceovers)
            if preferred_voiceovers is not None
            else await _ordered_voiceovers_for_profile(
                db,
                profile_id,
                str(title_row["content_kind"]),
                str(ep_row["available_audio_json"]),
            )
        )
        if (
            preferred_voiceovers is None
            and prefer_anime_orig
            and str(title_row["content_kind"]) == "ANIME"
        ):
            orig_prefs = ["Оригинал (Японский)", "Оригинал", "Japanese", "ORIGINAL", "ja", "RAW"]
            studios = orig_prefs + [s for s in studios if s not in orig_prefs]

        now = utc_now()
        now_str = to_iso_utc(now)
        safe_cache_cutoff = to_iso_utc(now + timedelta(seconds=60))
        assert now_str is not None and safe_cache_cutoff is not None

        # 0. Priority #1: ready episode cached on local disk / SD card
        if not bypass_offline_cache:
            try:
                disk_row = await db.fetchone(
                    "SELECT * FROM cached_episodes WHERE episode_id = ? AND status = 'READY' LIMIT 1",
                    (episode_id,),
                )
            except Exception:
                disk_row = None
            if disk_row is not None and os.path.isfile(str(disk_row["file_path"])):
                from app.api.web_v1.auth import sign_media_access_token

                file_ext = Path(str(disk_row["file_path"])).suffix.lower()
                fmt = "HLS" if file_ext == ".ts" and ui_mode == "senior_tv" else "MP4"
                token = sign_media_access_token(episode_id)
                local_url = f"/api/web/v1/cached-media/{episode_id}?token={token}"
                expires_str = to_iso_utc(now + timedelta(hours=12)) or now_str
                studio = str(disk_row["voiceover"] or "Локальный кэш")
                dto_cached = ResolvedStreamDTO(
                    upstream_url=local_url,
                    fallback_upstream_url=None,
                    format=fmt,  # type: ignore[arg-type]
                    resolution_height=effective_height,
                    audio_label=studio,
                    studio_name=studio,
                    audio_type="DUB",
                    http_headers={},
                    use_proxy=False,
                )
                return {
                    "stream_id": f"disk_{episode_id[:12]}",
                    "title_row": title_row,
                    "ep_row": ep_row,
                    "resolved": dto_cached,
                    "winning_source_id": "offline_cache",
                    "stream_url": local_url,
                    "fallback_url": None,
                    "client_headers": {},
                    "expires_str": expires_str,
                    "cache_hit": True,
                    "is_cached": True,
                }

        # 1. Fast, idempotent stream_cache check (only when legacy caller omits variant_pool_cache
        #    and does not request a specific variant/studio/remux)
        if (
            not force_refresh
            and variant_pool_cache is None
            and not variant_id
            and not studio_key
            and not audio_type
            and not preferred_transport
            and not preferred_source_id
            and not preferred_info_hash
            and include_torrents is None
            and not prefer_remux
        ):
            cached_rows = await db.fetchall(
                """
                SELECT sc.*, s.provider_key
                FROM stream_cache sc
                JOIN sources s ON s.source_id = sc.source_id
                WHERE sc.title_id = ?
                  AND sc.episode_id = ?
                  AND sc.resolution_height = ?
                  AND s.enabled = 1
                  AND sc.expires_at > ?
                  AND (sc.profile_id = ? OR sc.profile_id IS NULL)
                ORDER BY CASE WHEN sc.profile_id = ? THEN 0 ELSE 1 END,
                         sc.updated_at DESC
                LIMIT 5
                """,
                (
                    title_id,
                    episode_id,
                    effective_height,
                    safe_cache_cutoff,
                    profile_id,
                    profile_id,
                ),
            )
            for sc in cached_rows:
                cached_studio = str(sc["studio_name"] or "")
                if studios and cached_studio != studios[0]:
                    continue
                up_url = str(sc["upstream_url"])
                if require_tv_compat and is_tv_incompatible_release(
                    up_url, max_height=effective_height
                ):
                    continue
                try:
                    hdrs = json.loads(str(sc["upstream_headers_json"] or "{}"))
                    if not isinstance(hdrs, dict):
                        hdrs = {}
                except Exception:
                    hdrs = {}

                use_proxy_val = (
                    bool(sc["use_proxy"])
                    if "use_proxy" in sc.keys()
                    else (str(sc["provider_key"]) == "seed_demo")
                )
                stream_id = str(sc["stream_id"])
                stream_url, fallback_url, client_headers = _format_playback_urls(
                    stream_id,
                    use_proxy=use_proxy_val,
                    resolution_height=int(sc["resolution_height"]),
                    upstream_url=up_url,
                    fallback_upstream_url=sc["fallback_upstream_url"],
                    upstream_headers={str(k): str(v) for k, v in hdrs.items()},
                )
                cached_dto = ResolvedStreamDTO(
                    upstream_url=up_url,
                    fallback_upstream_url=sc["fallback_upstream_url"],
                    format=str(sc["format"]),  # type: ignore[arg-type]
                    resolution_height=int(sc["resolution_height"]),
                    audio_label=str(sc["audio_label"]),
                    studio_name=cached_studio,
                    audio_type=str(sc["audio_type"]),  # type: ignore[arg-type]
                    http_headers={str(k): str(v) for k, v in hdrs.items()},
                    use_proxy=use_proxy_val,
                )
                return {
                    "stream_id": stream_id,
                    "title_row": title_row,
                    "ep_row": ep_row,
                    "resolved": cached_dto,
                    "winning_source_id": str(sc["source_id"]),
                    "stream_url": stream_url,
                    "fallback_url": fallback_url,
                    "client_headers": client_headers,
                    "expires_str": str(sc["expires_at"]),
                    "cache_hit": True,
                }

        # 1.5 UnifiedStreamAggregator (parallel HTTP + torrent fan-out + Tier-1 RAM pool cache)
        from app.services.stream_aggregator import UnifiedStreamAggregator

        ep_count_row = await db.fetchone(
            f"""
            SELECT {released_episodes_count_sql("t")} AS cnt
            FROM titles t
            WHERE t.title_id = ?
            """,
            (title_id,),
        )
        total_eps_count = int(ep_count_row["cnt"]) if ep_count_row else 0
        title_dict = dict(title_row)
        title_dict["episodes_count"] = total_eps_count

        agg_result = await UnifiedStreamAggregator.resolve(
            db,
            registry,
            title_row=title_dict,
            ep_row=dict(ep_row),
            ui_mode=ui_mode,
            max_height=effective_height,
            require_tv_compat=require_tv_compat,
            preferred_voiceovers=studios,
            prefer_anime_original_no_subs=prefer_anime_orig,
            variant_id=variant_id,
            studio_key=studio_key,
            audio_type=audio_type,
            preferred_transport=preferred_transport,
            preferred_source_id=preferred_source_id,
            preferred_info_hash=preferred_info_hash,
            include_torrents=include_torrents,
            prefer_remux=prefer_remux,
            force_refresh=force_refresh,
            variant_pool_cache=variant_pool_cache,
        )
        if agg_result is not None:
            sel_v = agg_result.selected_variant
            use_proxy_agg = bool(agg_result.use_proxy)
            resolved_agg = ResolvedStreamDTO(
                upstream_url=agg_result.stream_url,
                fallback_upstream_url=agg_result.fallback_url,
                format=agg_result.stream_format,  # type: ignore[arg-type]
                resolution_height=agg_result.resolution_height,
                audio_label=sel_v.studio_name,
                studio_name=sel_v.studio_name,
                audio_type=sel_v.audio_type,  # type: ignore[arg-type]
                http_headers=dict(agg_result.headers),
                use_proxy=use_proxy_agg,
                needs_codec_filter=bool(agg_result.needs_codec_filter),
                intro_start_sec=agg_result.intro_start_sec,
                intro_end_sec=agg_result.intro_end_sec,
                credits_start_sec=agg_result.credits_start_sec,
                subtitles=list(agg_result.subtitles),
            )
            if (
                sel_v.transport == "http"
                and require_tv_compat
                and agg_result.stream_format == "HLS"
                and not use_proxy_agg
                and agg_result.stream_url.startswith(("http://", "https://"))
            ):
                try:
                    resolved_agg = await _evaluate_hls_codec_need(
                        registry.http_client,
                        resolved_agg,
                        require_tv_compat=require_tv_compat,
                        max_height=effective_height,
                    )
                except IncompatibleCodecError:
                    resolved_agg.use_proxy = True
                    resolved_agg.needs_codec_filter = True
            winning_src = sel_v.source_id or "stream_aggregator"

            try:
                await db.execute(
                    "UPDATE titles SET playable_status = 'verified', playable_checked_at = ? WHERE title_id = ?",
                    (now_str, title_id),
                )
            except Exception:
                pass

            if agg_result.duration_sec > 15 and int(ep_row["duration_sec"] or 0) <= 15:
                try:
                    await db.execute(
                        "UPDATE episodes SET duration_sec = ?, updated_at = ? WHERE title_id = ? AND episode_id = ?",
                        (agg_result.duration_sec, now_str, title_id, episode_id),
                    )
                except Exception:
                    pass

            if (
                resolved_agg.intro_start_sec is not None
                or resolved_agg.intro_end_sec is not None
                or resolved_agg.credits_start_sec is not None
            ):
                await db.execute(
                    """
                    UPDATE episodes
                    SET intro_start_sec = COALESCE(?, intro_start_sec),
                        intro_end_sec = COALESCE(?, intro_end_sec),
                        credits_start_sec = COALESCE(?, credits_start_sec),
                        updated_at = ?
                    WHERE title_id = ? AND episode_id = ?
                    """,
                    (
                        resolved_agg.intro_start_sec,
                        resolved_agg.intro_end_sec,
                        resolved_agg.credits_start_sec,
                        now_str,
                        title_id,
                        episode_id,
                    ),
                )
                ep_row_refreshed = await db.fetchone(
                    "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
                    (title_id, episode_id),
                )
                if ep_row_refreshed is not None:
                    ep_row = ep_row_refreshed

            expires_str = to_iso_utc(now + timedelta(seconds=settings.stream_ttl_seconds))
            assert expires_str is not None
            stream_id = f"str_{secrets.token_hex(6)}"
            # Store in stream_cache so /api/v1/stream/{stream_id} proxy routes work for proxied HTTP
            try:
                await db.execute(
                    """
                    INSERT INTO stream_cache (
                        stream_id, title_id, episode_id, profile_id, source_id, external_episode_id,
                        audio_label, studio_name, audio_type, format, resolution_height,
                        upstream_url, fallback_upstream_url, upstream_headers_json, use_proxy,
                        expires_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stream_id,
                        title_id,
                        episode_id,
                        profile_id,
                        winning_src,
                        str(ep_row["external_episode_id"]),
                        resolved_agg.audio_label,
                        resolved_agg.studio_name,
                        resolved_agg.audio_type,
                        resolved_agg.format,
                        resolved_agg.resolution_height,
                        resolved_agg.upstream_url,
                        resolved_agg.fallback_upstream_url,
                        json.dumps(resolved_agg.http_headers, ensure_ascii=False),
                        1 if resolved_agg.use_proxy else 0,
                        expires_str,
                        now_str,
                        now_str,
                    ),
                )
            except Exception as exc:
                logger.debug("stream_cache insert skipped for %s: %s", stream_id, exc)

            if sel_v.transport == "torrent":
                stream_url = resolved_agg.upstream_url
                fallback_url = resolved_agg.fallback_upstream_url
                client_headers: dict[str, str] = {}
            else:
                stream_url, fallback_url, client_headers = _format_playback_urls(
                    stream_id,
                    use_proxy=resolved_agg.use_proxy,
                    resolution_height=resolved_agg.resolution_height,
                    upstream_url=resolved_agg.upstream_url,
                    fallback_upstream_url=resolved_agg.fallback_upstream_url,
                    upstream_headers=resolved_agg.http_headers,
                )

            return {
                "stream_id": stream_id,
                "title_row": title_row,
                "ep_row": ep_row,
                "resolved": resolved_agg,
                "winning_source_id": winning_src,
                "stream_url": stream_url,
                "fallback_url": fallback_url,
                "remux_url": agg_result.remux_url,
                "client_headers": client_headers,
                "expires_str": expires_str,
                "cache_hit": agg_result.from_cache,
                "prefer_anime_original_no_subs": prefer_anime_orig,
                "duration_sec": agg_result.duration_sec or int(ep_row["duration_sec"] or 0),
                "selected_variant_id": sel_v.variant_id,
                "selected_studio_key": sel_v.studio_key,
                "selected_info_hash": (
                    sel_v.info_hash
                    or (agg_result.torrent_meta.get("info_hash") if agg_result.torrent_meta else None)
                ),
                "remux_active": bool(
                    agg_result.torrent_meta.get("remux_active", False)
                    if agg_result.torrent_meta
                    else False
                ),
                "transport": sel_v.transport,
                "available_audio": agg_result.available_audio,
                "quality_variants": agg_result.quality_variants,
                "alternative_streams": agg_result.quality_variants,
                "playback_options": agg_result.playback_options,
                "torrent_meta": agg_result.torrent_meta,
                "source_stats": agg_result.source_stats,
            }

        # 2. Legacy multi-source priority waterfall fallback (stream_priority ASC)
        ext_ids = await get_title_external_ids(db, title_id)
        source_rows = await db.fetchall(
            """
            SELECT * FROM sources
            WHERE enabled = 1
            ORDER BY COALESCE(stream_priority, priority) ASC, priority ASC, source_id ASC
            """
        )

        attempts_errors: list[str] = []
        playable_sources_tried = 0
        resolved: ResolvedStreamDTO | None = None
        winning_source_id: str | None = None
        per_source_timeout = float(getattr(settings, "provider_resolve_timeout_sec", 15.0))

        for src in source_rows:
            src_id = str(src["source_id"])
            pkey = str(src["provider_key"])
            provider = registry.get(pkey)
            if provider is None or provider.is_metadata_only:
                continue
            if pkey == "stremio_addon":
                blob = f"{src_id} {src['name'] or ''} {src['base_url'] or ''} {src['config_json'] or ''}".lower()
                if "torrentio" in blob and not any(
                    kw in blob for kw in ("realdebrid", "alldebrid", "premiumize", "torbox", "debrid")
                ):
                    continue
            playable_sources_tried += 1

            src_cfg = _parse_config_json(src["config_json"])
            proxy_policy = await resolve_source_proxy_policy(db, src)
            src_cfg["_proxy_policy"] = proxy_policy.to_config_dict()
            ctx = PlaybackContextDTO(
                title_id=title_id,
                episode_id=episode_id,
                title=str(title_row["title"]),
                original_title=title_row["original_title"],
                romaji_title=title_row["romaji_title"],
                year=int(title_row["year"] or 0),
                content_type=str(title_row["type"]),  # type: ignore[arg-type]
                content_kind=str(title_row["content_kind"]),
                season_number=int(ep_row["season_number"] or 0),
                episode_number=int(ep_row["episode_number"] or 0),
                episodes_count=total_eps_count,
                title_source_id=str(title_row["source_id"]),
                external_id=str(title_row["external_id"]),
                external_episode_id=str(ep_row["external_episode_id"]),
                ui_mode=ui_mode,  # type: ignore[arg-type]
                require_tv_compatible=require_tv_compat,
                max_height=effective_height,
                preferred_voiceovers=studios,
                external_ids=ext_ids,
                source_id=src_id,
                source_base_url=src["base_url"],
                source_config=src_cfg,
            )

            try:
                candidate = await asyncio.wait_for(
                    provider.resolve_for_title(ctx),
                    timeout=per_source_timeout,
                )
            except asyncio.TimeoutError:
                msg = f"{src_id}: timeout ({per_source_timeout:.1f}s)"
                logger.warning("Playback waterfall timeout: %s", msg)
                attempts_errors.append(msg)
                continue
            except ProviderError as exc:
                if exc.status_code in (401, 403):
                    secret_name = str(
                        src_cfg.get("secret_name") or f"SOURCE_{src_id.upper()}"
                    )
                    await provider.handle_http_auth_error(
                        db,
                        source_id=src_id,
                        secret_name=secret_name,
                        status_code=exc.status_code,
                        detail=exc.message,
                    )
                logger.warning("Playback waterfall %s skipped: %s", src_id, exc.message)
                attempts_errors.append(f"{src_id}: {exc.message}")
                continue
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                if code in (401, 403):
                    secret_name = str(
                        src_cfg.get("secret_name") or f"SOURCE_{src_id.upper()}"
                    )
                    await provider.handle_http_auth_error(
                        db,
                        source_id=src_id,
                        secret_name=secret_name,
                        status_code=code,
                        detail=f"HTTP {code}",
                    )
                logger.warning("Playback waterfall %s HTTP %s", src_id, code)
                attempts_errors.append(f"{src_id}: HTTP {code}")
                continue
            except Exception as exc:
                logger.warning("Playback waterfall %s failed: %s", src_id, exc)
                attempts_errors.append(f"{src_id}: {exc}")
                continue

            if not candidate or not candidate.upstream_url:
                attempts_errors.append(f"{src_id}: пустой URL")
                continue

            if require_tv_compat and is_tv_incompatible_release(
                candidate.upstream_url, max_height=effective_height
            ):
                attempts_errors.append(f"{src_id}: поток несовместим с ТВ (HEVC/4K)")
                continue

            try:
                hls_client = getattr(provider, "http_client", None)
                if proxy_policy.proxy_media and hasattr(provider, "_require_http_client"):
                    hls_client = provider._require_http_client(src_cfg)
                candidate = await _evaluate_hls_codec_need(
                    hls_client,
                    candidate,
                    require_tv_compat=require_tv_compat,
                    max_height=effective_height,
                )
            except IncompatibleCodecError as exc:
                attempts_errors.append(f"{src_id}: {exc.message}")
                continue

            resolved = candidate
            winning_source_id = src_id
            break

        # 3. Auto-fallback to best live torrent via TorrServer when direct HTTP extractors fail
        torrent_duration_sec = 0
        quality_variants: list[dict[str, Any]] = []
        alternative_streams: list[dict[str, Any]] = []
        if resolved is None or winning_source_id is None:
            torrent_fallback = await _try_auto_torrent_fallback(
                db,
                registry,
                title_row=title_row,
                ep_row=ep_row,
                ui_mode=ui_mode,
                require_tv_compat=require_tv_compat,
                effective_height=effective_height,
                studios=studios,
                prefer_anime_orig=prefer_anime_orig,
            )
            if torrent_fallback is not None:
                resolved = torrent_fallback["dto"]
                winning_source_id = torrent_fallback["winning_source_id"]
                torrent_duration_sec = int(torrent_fallback.get("duration_sec") or 0)
                quality_variants = list(torrent_fallback.get("quality_variants") or [])
                alternative_streams = list(torrent_fallback.get("alternative_streams") or [])

        if resolved is None or winning_source_id is None:
            if playable_sources_tried > 0:
                try:
                    await db.execute(
                        """
                        UPDATE titles
                        SET playable_status = CASE WHEN playable_status = 'verified' THEN 'verified' ELSE 'unavailable' END,
                            playable_checked_at = ?
                        WHERE title_id = ?
                        """,
                        (now_str, title_id),
                    )
                except Exception:
                    pass
            detail = (
                "; ".join(attempts_errors[-3:])
                if attempts_errors
                else "нет активных источников"
            )
            raise ApiError(
                503,
                "PROVIDER_UNAVAILABLE",
                f"Не удалось получить рабочий поток ({detail})",
                retryable=True,
                retry_after_sec=5,
            )

        try:
            await db.execute(
                "UPDATE titles SET playable_status = 'verified', playable_checked_at = ? WHERE title_id = ?",
                (now_str, title_id),
            )
        except Exception:
            pass

        expires_str = to_iso_utc(now + timedelta(seconds=settings.stream_ttl_seconds))
        assert expires_str is not None

        if resolved.external_id_updates:
            await upsert_title_external_ids(
                db, title_id, **resolved.external_id_updates
            )

        if torrent_duration_sec > 15 and int(ep_row["duration_sec"] or 0) <= 15:
            try:
                await db.execute(
                    "UPDATE episodes SET duration_sec = ?, updated_at = ? WHERE title_id = ? AND episode_id = ?",
                    (torrent_duration_sec, now_str, title_id, episode_id),
                )
            except Exception:
                pass

        if (
            resolved.intro_start_sec is not None
            or resolved.intro_end_sec is not None
            or resolved.credits_start_sec is not None
        ):
            await db.execute(
                """
                UPDATE episodes
                SET intro_start_sec = COALESCE(?, intro_start_sec),
                    intro_end_sec = COALESCE(?, intro_end_sec),
                    credits_start_sec = COALESCE(?, credits_start_sec),
                    updated_at = ?
                WHERE title_id = ? AND episode_id = ?
                """,
                (
                    resolved.intro_start_sec,
                    resolved.intro_end_sec,
                    resolved.credits_start_sec,
                    now_str,
                    title_id,
                    episode_id,
                ),
            )
            ep_row_refreshed = await db.fetchone(
                "SELECT * FROM episodes WHERE title_id = ? AND episode_id = ?",
                (title_id, episode_id),
            )
            if ep_row_refreshed is not None:
                ep_row = ep_row_refreshed

        stream_id = f"str_{secrets.token_hex(6)}"
        await db.execute(
            """
            INSERT INTO stream_cache (
                stream_id, title_id, episode_id, profile_id, source_id, external_episode_id,
                audio_label, studio_name, audio_type, format, resolution_height,
                upstream_url, fallback_upstream_url, upstream_headers_json, use_proxy,
                expires_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                stream_id,
                title_id,
                episode_id,
                profile_id,
                winning_source_id,
                str(ep_row["external_episode_id"]),
                resolved.audio_label,
                resolved.studio_name,
                resolved.audio_type,
                resolved.format,
                resolved.resolution_height,
                resolved.upstream_url,
                resolved.fallback_upstream_url,
                json.dumps(resolved.http_headers, ensure_ascii=False),
                1 if resolved.use_proxy else 0,
                expires_str,
                now_str,
                now_str,
            ),
        )

        stream_url, fallback_url, client_headers = _format_playback_urls(
            stream_id,
            use_proxy=resolved.use_proxy,
            resolution_height=resolved.resolution_height,
            upstream_url=resolved.upstream_url,
            fallback_upstream_url=resolved.fallback_upstream_url,
            upstream_headers=resolved.http_headers,
        )

        return {
            "stream_id": stream_id,
            "title_row": title_row,
            "ep_row": ep_row,
            "resolved": resolved,
            "winning_source_id": winning_source_id,
            "stream_url": stream_url,
            "fallback_url": fallback_url,
            "client_headers": client_headers,
            "expires_str": expires_str,
            "cache_hit": False,
            "prefer_anime_original_no_subs": prefer_anime_orig,
            "duration_sec": torrent_duration_sec or int(ep_row["duration_sec"] or 0),
            "quality_variants": quality_variants,
            "alternative_streams": alternative_streams,
        }

    @staticmethod
    async def resolve(
        db: Database,
        registry: ProviderRegistry,
        settings: Settings,
        profile_id: str,
        capabilities: dict[str, str],
        req: PlaybackResolveRequest,
        *,
        variant_pool_cache: Any = None,
    ) -> PlaybackResolveResponse:
        bundle = await PlaybackService.resolve_stream_chain(
            db,
            registry,
            settings,
            profile_id=profile_id,
            title_id=req.title_id,
            episode_id=req.episode_id,
            max_height=req.max_height,
            capabilities=capabilities,
            force_refresh=req.force_refresh,
            variant_pool_cache=variant_pool_cache,
        )
        title_row = bundle["title_row"]
        ep_row = bundle["ep_row"]
        resolved: ResolvedStreamDTO = bundle["resolved"]

        resume_sec = 0
        if not req.is_rewatch:
            prog_row = await db.fetchone(
                """
                SELECT position_sec, is_completed
                FROM watch_progress
                WHERE profile_id = ? AND title_id = ? AND episode_id = ?
                """,
                (profile_id, req.title_id, req.episode_id),
            )
            if prog_row is not None and int(prog_row["is_completed"]) == 0:
                resume_sec = max(0, int(prog_row["position_sec"]))

        is_movie = str(title_row["type"]) == "MOVIE"
        season_num = int(ep_row["season_number"])
        ep_num = int(ep_row["episode_number"])

        if is_movie:
            display_subtitle = str(title_row["year"])
            is_season_finale = False
            is_series_finale = True
            next_episode = None
        else:
            display_subtitle = f"Сезон {season_num} • Серия {ep_num}"
            _prev_row, next_row = await find_adjacent_episodes(db, req.title_id, season_num, ep_num)
            if next_row is None:
                is_season_finale = True
                is_series_finale = True
                next_episode = None
            else:
                nxt_season = int(next_row["season_number"])
                nxt_ep = int(next_row["episode_number"])
                is_new_season = nxt_season != season_num
                is_season_finale = is_new_season
                is_series_finale = False
                next_episode = NextEpisodeInfo(
                    episode_id=str(next_row["episode_id"]),
                    season_number=nxt_season,
                    episode_number=nxt_ep,
                    display_subtitle=f"Сезон {nxt_season} • Серия {nxt_ep}",
                    is_new_season_transition=is_new_season,
                )

        eff_dur = int(bundle.get("duration_sec") or 0) or int(ep_row["duration_sec"] or 0)
        return PlaybackResolveResponse(
            stream_id=bundle["stream_id"],
            title_id=req.title_id,
            episode_id=req.episode_id,
            display_title=str(title_row["title"]),
            display_subtitle=display_subtitle,
            stream_url=bundle["stream_url"],
            fallback_url=bundle["fallback_url"],
            format=resolved.format,
            resolution_height=resolved.resolution_height,
            audio_label=resolved.audio_label,
            http_headers=bundle["client_headers"],
            expires_at=bundle["expires_str"],
            duration_sec=eff_dur,
            resume_position_sec=resume_sec,
            credits_start_sec=(
                int(ep_row["credits_start_sec"])
                if ep_row["credits_start_sec"] is not None
                else None
            ),
            is_season_finale=is_season_finale,
            is_series_finale=is_series_finale,
            next_episode=next_episode,
            selected_variant_id=bundle.get("selected_variant_id"),
            selected_studio_key=bundle.get("selected_studio_key"),
            transport=str(bundle.get("transport") or "http"),
            remux_url=bundle.get("remux_url"),
            available_audio=list(bundle.get("available_audio") or []),
            quality_variants=list(bundle.get("quality_variants") or []),
            alternative_streams=list(bundle.get("alternative_streams") or []),
            playback_options=bundle.get("playback_options"),
            torrent_meta=bundle.get("torrent_meta"),
        )


async def resolve_playback(
    db: Database,
    registry: ProviderRegistry,
    settings: Settings,
    profile_id: str,
    capabilities: dict[str, str],
    req: PlaybackResolveRequest,
    *,
    variant_pool_cache: Any = None,
) -> PlaybackResolveResponse:
    return await PlaybackService.resolve(
        db=db,
        registry=registry,
        settings=settings,
        profile_id=profile_id,
        capabilities=capabilities,
        req=req,
        variant_pool_cache=variant_pool_cache,
    )
