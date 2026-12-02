"""Pre-resolve cross-ID enrichment (TMDB, TVmaze, Ani.zip) and script-aware SearchQuerySet builder.

Guarantees that movies, series, anime, donghua, and doramas have imdb_id/tmdb_id/mal_id
and clean Latin/English/Romaji search terms before fanning out to HTTP & torrent providers.
Uses a bounded Tier-1 RAM cache (negative cache 6h, positive alias cache 24h) to protect ARM64 RAM.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Mapping

import httpx

from app.core.beacon_bridge import beacon_bridge
from app.core.cache import TTLLRUCache
from app.core.proxy_router import (
    create_http_client,
    resolve_default_proxy_url,
    resolve_source_proxy_policy,
)
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.providers.base import TitleExternalIdsDTO
from app.providers.metadata_catalog import (
    get_title_external_ids,
    upsert_title_external_ids,
)
from app.providers.registry import ProviderRegistry
from app.services.stream_models import SearchQuerySet

logger = logging.getLogger("beacon.metadata_enricher")

# CJK Ideographs, Hiragana, Katakana, Hangul, Thai, Arabic
_NON_LATIN_ASIAN_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af\u1100-\u11ff\u0e00-\u0e7f\u0600-\u06ff]"
)
_CYRILLIC_RE = re.compile(r"[а-яА-ЯёЁ]")
_LATIN_RE = re.compile(r"[a-zA-Z]")

# Bounded RAM caches (no deepcopy, ARM64-safe)
_NEGATIVE_ENRICH_CACHE = TTLLRUCache(max_size=512, ttl_sec=21600.0, copy_values=False)  # 6 hours
_POSITIVE_ALIAS_CACHE = TTLLRUCache(max_size=512, ttl_sec=86400.0, copy_values=False)  # 24 hours


def has_non_latin_script(text: str | None) -> bool:
    """True when text contains CJK/Kana/Hangul/Thai/Arabic characters unusable on RuTracker/Torznab."""
    return bool(text and _NON_LATIN_ASIAN_RE.search(text))


def is_clean_latin_title(text: str | None) -> bool:
    """True when text contains Latin letters and no CJK/Hangul/Cyrillic scripts."""
    raw = (text or "").strip()
    if not raw:
        return False
    return bool(_LATIN_RE.search(raw)) and not has_non_latin_script(raw) and not _CYRILLIC_RE.search(raw)


def build_search_query_set(
    title_row: Mapping[str, Any],
    ext_ids: TitleExternalIdsDTO | None = None,
    *,
    en_title_override: str | None = None,
    romaji_override: str | None = None,
    ru_title_override: str | None = None,
    custom_query: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    absolute_episode: int | None = None,
) -> SearchQuerySet:
    """Build SearchQuerySet ensuring raw Kanji/Hangul/Hanzi never become search terms."""
    raw_title = str(title_row.get("title") or "").strip()
    raw_orig = str(title_row.get("original_title") or "").strip()
    raw_romaji = str(title_row.get("romaji_title") or "").strip()

    ru_title = (ru_title_override or "").strip()
    if has_non_latin_script(ru_title):
        ru_title = ""
    if not ru_title:
        if _CYRILLIC_RE.search(raw_title) and not has_non_latin_script(raw_title):
            ru_title = raw_title
        elif not has_non_latin_script(raw_title):
            ru_title = raw_title

    romaji_title = (romaji_override or raw_romaji).strip()
    if has_non_latin_script(romaji_title):
        romaji_title = ""

    en_title = (en_title_override or "").strip()
    if has_non_latin_script(en_title):
        en_title = ""
    if not en_title:
        if is_clean_latin_title(raw_orig):
            en_title = raw_orig
        elif is_clean_latin_title(raw_title):
            en_title = raw_title
        elif romaji_title and is_clean_latin_title(romaji_title):
            en_title = romaji_title

    # Never fall back to raw CJK/Hangul for ru_title; keep it clean or empty
    if not ru_title:
        ru_title = en_title or romaji_title

    year_val = int(title_row.get("year") or 0) or None
    ctype = "SERIES" if str(title_row.get("type") or "MOVIE").upper() == "SERIES" else "MOVIE"
    ckind = str(title_row.get("content_kind") or ctype).upper()

    return SearchQuerySet(
        ru_title=ru_title,
        en_title=en_title,
        romaji_title=romaji_title,
        raw_original_title=raw_orig,
        custom_query=(custom_query or "").strip(),
        imdb_id=ext_ids.imdb_id if ext_ids else None,
        tmdb_id=ext_ids.tmdb_id if ext_ids else None,
        kp_id=ext_ids.kp_id if ext_ids else None,
        mal_id=ext_ids.mal_id if ext_ids else None,
        anilist_id=ext_ids.anilist_id if ext_ids else None,
        shikimori_id=ext_ids.shikimori_id if ext_ids else None,
        tvmaze_id=ext_ids.tvmaze_id if ext_ids else None,
        thetvdb_id=ext_ids.thetvdb_id if ext_ids else None,
        year=year_val,
        content_type=ctype,
        content_kind=ckind,
        season=season,
        episode=episode,
        absolute_episode=absolute_episode,
    )


def _extract_english_from_tmdb_translations(data: Mapping[str, Any]) -> str | None:
    """Pick clean English title from TMDB append_to_response=translations payload."""
    tr_block = data.get("translations")
    if not isinstance(tr_block, Mapping):
        return None
    tr_list = tr_block.get("translations")
    if not isinstance(tr_list, list):
        return None
    for entry in tr_list:
        if not isinstance(entry, Mapping):
            continue
        iso = str(entry.get("iso_639_1") or "").lower()
        if iso != "en":
            continue
        tr_data = entry.get("data")
        if not isinstance(tr_data, Mapping):
            continue
        cand = str(tr_data.get("title") or tr_data.get("name") or "").strip()
        if cand and not has_non_latin_script(cand):
            return cand
    return None


def _parse_anizip_payload(payload: Any) -> dict[str, Any]:
    """Extract normalized IDs and ru/en/romaji titles from https://api.ani.zip/mappings."""
    if not isinstance(payload, Mapping):
        return {}
    mappings = payload.get("mappings")
    titles = payload.get("titles")
    out: dict[str, Any] = {}
    if isinstance(mappings, Mapping):
        raw_imdb = str(mappings.get("imdb_id") or "").strip()
        if raw_imdb.startswith("tt"):
            out["imdb_id"] = raw_imdb
        for src_key, dst_key in (
            ("themoviedb_id", "tmdb_id"),
            ("thetvdb_id", "thetvdb_id"),
            ("anilist_id", "anilist_id"),
            ("mal_id", "mal_id"),
        ):
            val = mappings.get(src_key)
            if val is not None and str(val).strip().isdigit():
                out[dst_key] = int(str(val).strip())
        raw_type = str(mappings.get("type") or "").upper()
        if raw_type == "MOVIE":
            out["tmdb_media_type"] = "movie"
        elif raw_type in ("TV", "OVA", "ONA", "SPECIAL"):
            out["tmdb_media_type"] = "tv"
    if isinstance(titles, Mapping):
        en_t = str(titles.get("en") or "").strip()
        romaji_t = str(titles.get("x-jat") or "").strip()
        ru_t = str(titles.get("ru") or "").strip()
        if en_t and not has_non_latin_script(en_t):
            out["en_title"] = en_t
        if romaji_t and not has_non_latin_script(romaji_t):
            out["romaji_title"] = romaji_t
        if ru_t and not has_non_latin_script(ru_t):
            out["ru_title"] = ru_t
    episodes_obj = payload.get("episodes")
    if isinstance(episodes_obj, Mapping):
        ep_maps: list[dict[str, Any]] = []
        for ep_key, ep_val in episodes_obj.items():
            if not isinstance(ep_val, Mapping):
                continue
            raw_s = ep_val.get("seasonNumber")
            raw_e = ep_val.get("episodeNumber")
            raw_abs = ep_val.get("absoluteEpisodeNumber")
            if raw_e is None and str(ep_key).isdigit():
                raw_e = int(str(ep_key))
            try:
                s_num = int(raw_s) if raw_s is not None else 1
                e_num = int(raw_e)
            except (TypeError, ValueError):
                continue
            if s_num < 0 or e_num < 0:
                continue
            abs_num: int | None = None
            if raw_abs is not None:
                try:
                    cand_abs = int(raw_abs)
                    if cand_abs >= 0:
                        abs_num = cand_abs
                except (TypeError, ValueError):
                    abs_num = None
            tvdb_ep_id: int | None = None
            if ep_val.get("tvdbId") is not None and str(ep_val.get("tvdbId")).strip().isdigit():
                tvdb_ep_id = int(str(ep_val["tvdbId"]).strip())
            anidb_eid = str(ep_val.get("anidbEid") or "").strip() or None
            air_date = str(ep_val.get("airDate") or "").strip()[:10] or None
            ep_maps.append(
                {
                    "season_number": s_num,
                    "episode_number": e_num,
                    "absolute_episode": abs_num,
                    "anidb_episode_id": anidb_eid,
                    "tvdb_episode_id": tvdb_ep_id,
                    "air_date": air_date,
                }
            )
        if ep_maps:
            out["episode_mappings"] = ep_maps[:500]
    return out


async def upsert_episode_mappings(
    db: Database,
    title_id: str,
    mappings: list[Mapping[str, Any]],
) -> int:
    """Persist bidirectional (season, episode) <-> absolute_episode mappings via UPSERT."""
    if not title_id or not mappings:
        return 0
    now_str = now_iso()
    rows_to_write: list[tuple[Any, ...]] = []
    for item in mappings:
        try:
            s_num = int(item["season_number"])
            e_num = int(item["episode_number"])
        except (KeyError, TypeError, ValueError):
            continue
        if s_num < 0 or e_num < 0:
            continue
        abs_ep = item.get("absolute_episode")
        abs_val = int(abs_ep) if (abs_ep is not None and int(abs_ep) >= 0) else None
        rows_to_write.append(
            (
                title_id,
                s_num,
                e_num,
                abs_val,
                item.get("anidb_episode_id"),
                item.get("tvdb_episode_id"),
                item.get("air_date"),
                now_str,
            )
        )
    if not rows_to_write:
        return 0
    await db.executemany(
        """
        INSERT INTO title_episode_mappings (
            title_id, season_number, episode_number, absolute_episode,
            anidb_episode_id, tvdb_episode_id, air_date, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(title_id, season_number, episode_number) DO UPDATE SET
            absolute_episode = COALESCE(excluded.absolute_episode, title_episode_mappings.absolute_episode),
            anidb_episode_id = COALESCE(excluded.anidb_episode_id, title_episode_mappings.anidb_episode_id),
            tvdb_episode_id = COALESCE(excluded.tvdb_episode_id, title_episode_mappings.tvdb_episode_id),
            air_date = COALESCE(excluded.air_date, title_episode_mappings.air_date),
            updated_at = excluded.updated_at
        """,
        rows_to_write,
    )
    return len(rows_to_write)


async def resolve_absolute_episode(
    db: Database,
    title_id: str,
    season_number: int | None,
    episode_number: int | None,
) -> int | None:
    """Fast lookup (season, episode) -> absolute_episode via UNIQUE(title_id, season_number, episode_number)."""
    if not title_id or season_number is None or episode_number is None:
        return None
    try:
        row = await db.fetchone(
            """
            SELECT absolute_episode
            FROM title_episode_mappings
            WHERE title_id = ? AND season_number = ? AND episode_number = ?
            LIMIT 1
            """,
            (title_id, int(season_number), int(episode_number)),
        )
        if row is not None and row["absolute_episode"] is not None:
            return int(row["absolute_episode"])
        s_num = int(season_number)
        e_num = int(episode_number)
        if s_num > 1 and e_num > 0:
            prior_row = await db.fetchone(
                """
                SELECT COUNT(DISTINCT season_number || ':' || episode_number) AS prior_cnt
                FROM episodes
                WHERE title_id = ?
                  AND season_number >= 1
                  AND season_number < ?
                  AND episode_number > 0
                """,
                (title_id, s_num),
            )
            if prior_row is not None and int(prior_row["prior_cnt"] or 0) > 0:
                return int(prior_row["prior_cnt"]) + e_num
    except Exception:
        pass
    return None


async def resolve_season_episode_from_absolute(
    db: Database,
    title_id: str,
    absolute_episode: int | None,
) -> tuple[int, int] | None:
    """Fast reverse lookup absolute_episode -> (season_number, episode_number) via idx_title_episode_mappings_abs."""
    if not title_id or absolute_episode is None or int(absolute_episode) < 0:
        return None
    try:
        row = await db.fetchone(
            """
            SELECT season_number, episode_number
            FROM title_episode_mappings
            WHERE title_id = ? AND absolute_episode = ?
            LIMIT 1
            """,
            (title_id, int(absolute_episode)),
        )
        if row is not None:
            return int(row["season_number"]), int(row["episode_number"])
    except Exception:
        pass
    return None


async def ensure_playback_ids(
    db: Database,
    registry: ProviderRegistry | None,
    *,
    title_id: str,
    title_row: Mapping[str, Any],
    ext_ids: TitleExternalIdsDTO | None,
    season: int | None = None,
    episode: int | None = None,
    custom_query: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[TitleExternalIdsDTO | None, SearchQuerySet]:
    """Enrich missing cross-platform IDs & Latin/EN title before resolving playback.

    Checks:
    1. TMDB `/3/{media_type}/{id}?append_to_response=external_ids,translations`
    2. TVmaze `/shows/{id}`
    3. Ani.zip `https://api.ani.zip/mappings?mal_id=...` / `?anilist_id=...`

    Negative lookups are cached in RAM for 6 hours to avoid repeated upstream hits on ARM64.
    """
    tmdb_id = ext_ids.tmdb_id if ext_ids else None
    tmdb_media_type = ext_ids.tmdb_media_type if ext_ids else None
    tvmaze_id = ext_ids.tvmaze_id if ext_ids else None
    mal_id = ext_ids.mal_id if ext_ids else None
    anilist_id = ext_ids.anilist_id if ext_ids else None
    shikimori_id = ext_ids.shikimori_id if ext_ids else None

    ext_ref = str(title_row.get("external_id") or "").strip()
    if tmdb_id is None:
        m_ref = re.match(r"^(movie|tv):(\d+)$", ext_ref, re.IGNORECASE)
        if m_ref:
            tmdb_media_type = tmdb_media_type or m_ref.group(1).lower()
            tmdb_id = int(m_ref.group(2))
        else:
            m_tid = re.match(r"^ttl_tmdb_(movie|tv)_(\d+)$", title_id, re.IGNORECASE)
            if m_tid:
                tmdb_media_type = tmdb_media_type or m_tid.group(1).lower()
                tmdb_id = int(m_tid.group(2))

    if shikimori_id is None:
        m_shiki = re.match(r"^ttl_shiki_(\d+)$", title_id, re.IGNORECASE)
        if m_shiki:
            shikimori_id = m_shiki.group(1)
    if mal_id is None and shikimori_id and str(shikimori_id).isdigit():
        mal_id = int(str(shikimori_id))
    if anilist_id is None:
        m_al = re.match(r"^ttl_(?:anilist|al)_(\d+)$", title_id, re.IGNORECASE)
        if m_al:
            anilist_id = int(m_al.group(1))
    if tvmaze_id is None:
        m_tvm = re.match(r"^ttl_tvmaze_(\d+)$", title_id, re.IGNORECASE)
        if m_tvm:
            tvmaze_id = int(m_tvm.group(1))

    cached_aliases = _POSITIVE_ALIAS_CACHE.get(title_id) or {}
    en_title_override: str | None = cached_aliases.get("en_title")
    romaji_override: str | None = cached_aliases.get("romaji_title")
    ru_title_override: str | None = cached_aliases.get("ru_title")

    has_imdb = bool(ext_ids and ext_ids.imdb_id)
    orig_is_cjk = has_non_latin_script(str(title_row.get("original_title") or ""))
    needs_latin = orig_is_cjk and not en_title_override and not is_clean_latin_title(str(title_row.get("romaji_title") or ""))

    neg_key = f"neg:{title_id}"
    if (has_imdb and not needs_latin) or _NEGATIVE_ENRICH_CACHE.get(neg_key):
        abs_ep = await resolve_absolute_episode(db, title_id, season, episode)
        qs = build_search_query_set(
            title_row,
            ext_ids,
            en_title_override=en_title_override,
            romaji_override=romaji_override,
            ru_title_override=ru_title_override,
            custom_query=custom_query,
            season=season,
            episode=episode,
            absolute_episode=abs_ep,
        )
        return ext_ids, qs

    discovered: dict[str, Any] = {}

    shared_direct_client = http_client or (
        getattr(registry, "http_client", None) if registry is not None else None
    )
    shared_proxy_manager = (
        getattr(registry, "proxy_manager", None) if registry is not None else None
    )

    async def _fetch_json(
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        proxy_url: str | None = None,
        timeout: float = 3.5,
    ) -> Any | None:
        eff_timeout = httpx.Timeout(timeout, connect=min(2.0, timeout))
        if proxy_url and shared_proxy_manager is not None:
            try:
                proxy_hc = shared_proxy_manager.get_proxy_client(proxy_url)
                resp = await proxy_hc.get(url, params=params, headers=headers, timeout=eff_timeout)
                if resp.status_code == 200:
                    return resp.json()
            except Exception as exc:
                logger.debug("Metadata enrichment proxied GET %s failed: %s", url, exc)
            return None

        if shared_direct_client is not None and not proxy_url:
            try:
                resp = await shared_direct_client.get(
                    url, params=params, headers=headers, timeout=eff_timeout
                )
                if resp.status_code == 200:
                    return resp.json()
            except Exception as exc:
                logger.debug("Metadata enrichment GET %s failed: %s", url, exc)
            return None

        hc = create_http_client(
            proxy_url=proxy_url,
            timeout=eff_timeout,
        )
        try:
            resp = await hc.get(url, params=params, headers=headers)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            logger.debug("Metadata enrichment GET %s failed: %s", url, exc)
        finally:
            await hc.aclose()
        return None

    default_proxy: str | None = None
    try:
        default_proxy = await resolve_default_proxy_url(db)
    except Exception:
        default_proxy = None

    # 1. TMDB /3/{media_type}/{id}?append_to_response=external_ids,translations
    if tmdb_id and (not has_imdb or needs_latin):
        api_key: str | None = None
        if registry is not None:
            tmdb_prov = registry.get("tmdb_catalog")
            if tmdb_prov is not None and hasattr(tmdb_prov, "_get_api_key"):
                try:
                    api_key = tmdb_prov._get_api_key()
                except Exception:
                    api_key = None
        if not api_key:
            raw_k = beacon_bridge.get_secret("TMDB_API_KEY")
            api_key = raw_k.strip() if raw_k and raw_k.strip() else None

        if api_key:
            media_type = (
                tmdb_media_type
                if tmdb_media_type in ("movie", "tv")
                else ("movie" if str(title_row.get("type") or "") == "MOVIE" else "tv")
            )
            tmdb_proxy = default_proxy
            try:
                tmdb_src = await db.fetchone(
                    "SELECT proxy_mode, proxy_profile_id, proxy_media FROM sources WHERE provider_key = 'tmdb_catalog' AND enabled = 1 LIMIT 1"
                )
                if tmdb_src is not None:
                    pol = await resolve_source_proxy_policy(db, tmdb_src)
                    tmdb_proxy = pol.proxy_url or default_proxy
            except Exception:
                pass

            headers = {"Accept": "application/json"}
            params: dict[str, Any] = {
                "append_to_response": "external_ids,translations",
                "language": "en-US",
            }
            if api_key.startswith("eyJ") or len(api_key) > 45:
                headers["Authorization"] = f"Bearer {api_key}"
            else:
                params["api_key"] = api_key

            data = await _fetch_json(
                f"https://api.themoviedb.org/3/{media_type}/{int(tmdb_id)}",
                params=params,
                headers=headers,
                proxy_url=tmdb_proxy,
                timeout=3.5,
            )
            if isinstance(data, Mapping):
                ext_block = data.get("external_ids")
                if isinstance(ext_block, Mapping):
                    cand_imdb = str(ext_block.get("imdb_id") or "").strip()
                    if cand_imdb.startswith("tt"):
                        discovered["imdb_id"] = cand_imdb
                    tvdb_raw = ext_block.get("tvdb_id")
                    if tvdb_raw is not None and str(tvdb_raw).isdigit():
                        discovered["thetvdb_id"] = int(str(tvdb_raw))
                en_direct = str(data.get("title") or data.get("name") or "").strip()
                if en_direct and not has_non_latin_script(en_direct):
                    en_title_override = en_direct
                else:
                    en_tr = _extract_english_from_tmdb_translations(data)
                    if en_tr:
                        en_title_override = en_tr
                discovered["tmdb_id"] = int(tmdb_id)
                discovered["tmdb_media_type"] = media_type

    # 2. TVmaze lookup (no API key required)
    if tvmaze_id and not (has_imdb or discovered.get("imdb_id")):
        tvm_data = await _fetch_json(
            f"https://api.tvmaze.com/shows/{int(tvmaze_id)}",
            proxy_url=default_proxy,
            timeout=3.5,
        )
        if isinstance(tvm_data, Mapping):
            ext_obj = tvm_data.get("externals")
            if isinstance(ext_obj, Mapping):
                cand_imdb = str(ext_obj.get("imdb") or "").strip()
                if cand_imdb.startswith("tt"):
                    discovered["imdb_id"] = cand_imdb
                tvdb_raw = ext_obj.get("thetvdb")
                if tvdb_raw is not None and str(tvdb_raw).isdigit():
                    discovered["thetvdb_id"] = int(str(tvdb_raw))
            show_name = str(tvm_data.get("name") or "").strip()
            if show_name and not has_non_latin_script(show_name) and not en_title_override:
                en_title_override = show_name

    # 3. Ani.zip lookup for Anime / Donghua (mal_id, anilist_id, or shikimori_id)
    if (mal_id or anilist_id) and (
        not (has_imdb or discovered.get("imdb_id"))
        or not (tmdb_id or discovered.get("tmdb_id"))
        or not en_title_override
    ):
        anizip_params: dict[str, Any] = {}
        if mal_id:
            anizip_params["mal_id"] = int(mal_id)
        elif anilist_id:
            anizip_params["anilist_id"] = int(anilist_id)

        az_payload = await _fetch_json(
            "https://api.ani.zip/mappings",
            params=anizip_params,
            headers={"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"},
            proxy_url=default_proxy,
            timeout=3.5,
        )
        parsed_az = _parse_anizip_payload(az_payload)
        if parsed_az:
            for k in ("imdb_id", "tmdb_id", "tmdb_media_type", "thetvdb_id", "anilist_id", "mal_id"):
                if parsed_az.get(k) and not discovered.get(k):
                    discovered[k] = parsed_az[k]
            if parsed_az.get("en_title") and not en_title_override:
                en_title_override = parsed_az["en_title"]
            if parsed_az.get("romaji_title") and not romaji_override:
                romaji_override = parsed_az["romaji_title"]
            if parsed_az.get("ru_title") and not ru_title_override:
                ru_title_override = parsed_az["ru_title"]
            if parsed_az.get("episode_mappings"):
                try:
                    await upsert_episode_mappings(db, title_id, parsed_az["episode_mappings"])
                except Exception as exc:
                    logger.debug("Persist Ani.zip episode mappings failed for %s: %s", title_id, exc)

    # Cache positive aliases in RAM (24h)
    if en_title_override or romaji_override or ru_title_override:
        _POSITIVE_ALIAS_CACHE.set(
            title_id,
            {
                "en_title": en_title_override,
                "romaji_title": romaji_override,
                "ru_title": ru_title_override,
            },
        )

    updated_ext = ext_ids
    persist_kwargs = {
        k: v
        for k, v in discovered.items()
        if k in ("tmdb_id", "tmdb_media_type", "imdb_id", "thetvdb_id", "anilist_id", "mal_id") and v is not None
    }
    if persist_kwargs:
        try:
            await upsert_title_external_ids(db, title_id, **persist_kwargs)
            refreshed = await get_title_external_ids(db, title_id)
            if refreshed is not None:
                updated_ext = refreshed
        except Exception as exc:
            logger.debug("Persist enriched external IDs failed for %s: %s", title_id, exc)
    else:
        # Remember negative miss for 6 hours so we don't hammer TMDB/Ani.zip on retries
        if not (updated_ext and updated_ext.imdb_id):
            _NEGATIVE_ENRICH_CACHE.set(neg_key, True)

    abs_ep = await resolve_absolute_episode(db, title_id, season, episode)
    qs = build_search_query_set(
        title_row,
        updated_ext,
        en_title_override=en_title_override,
        romaji_override=romaji_override,
        ru_title_override=ru_title_override,
        custom_query=custom_query,
        season=season,
        episode=episode,
        absolute_episode=abs_ep,
    )
    return updated_ext, qs
