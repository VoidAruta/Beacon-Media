"""AniList GraphQL + Ani.zip cross-ID & episode metadata provider (no API key required)."""
from __future__ import annotations

import logging
import re
import time
from collections import OrderedDict
from typing import Any, Literal

import httpx

from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    clamp_catalog_limit,
    is_future_air_date,
    release_episode_sort_key,
    utc_today_iso,
)

logger = logging.getLogger("beacon.provider.anilist")

DEFAULT_ANILIST_URL = "https://graphql.anilist.co"
DEFAULT_ANIZIP_URL = "https://api.ani.zip/mappings"
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTISPACE_RE = re.compile(r"\s+")

_ANILIST_CATALOG_QUERY = """
query ($page: Int, $perPage: Int, $search: String, $sort: [MediaSort], $seasonYear: Int) {
  Page(page: $page, perPage: $perPage) {
    media(
      type: ANIME
      search: $search
      sort: $sort
      seasonYear: $seasonYear
      isAdult: false
    ) {
      id
      idMal
      format
      status
      episodes
      duration
      seasonYear
      startDate { year month day }
      averageScore
      popularity
      countryOfOrigin
      genres
      description(asHtml: false)
      title { romaji english native }
      coverImage { large extraLarge }
      bannerImage
      nextAiringEpisode { airingAt episode }
    }
  }
}
"""

_ANILIST_DETAIL_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    id
    idMal
    format
    status
    episodes
    duration
    seasonYear
    startDate { year month day }
    averageScore
    popularity
    countryOfOrigin
    genres
    description(asHtml: false)
    title { romaji english native }
    coverImage { large extraLarge }
    bannerImage
    nextAiringEpisode { airingAt episode }
    relations {
      edges {
        relationType
        node {
          id
          idMal
          format
          seasonYear
          title { romaji english native }
        }
      }
    }
  }
}
"""


def _strip_html(text: str | None) -> str:
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub(" ", str(text))
    return _MULTISPACE_RE.sub(" ", cleaned).strip()


def _format_start_date(sd: dict[str, Any] | None) -> str | None:
    if not isinstance(sd, dict) or not sd.get("year"):
        return None
    y = int(sd["year"])
    m = int(sd.get("month") or 1)
    d = int(sd.get("day") or 1)
    return f"{y:04d}-{m:02d}-{d:02d}"


def _map_status(status: str | None) -> Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"]:
    s = str(status or "").upper()
    if s == "RELEASING":
        return "ONGOING"
    if s == "NOT_YET_RELEASED":
        return "ANNOUNCED"
    return "COMPLETED"


def _country_label_for_origin(origin: str | None) -> tuple[str, str]:
    code = str(origin or "JP").upper()
    if code == "CN":
        return "Китай", "zh"
    if code == "KR":
        return "Южная Корея", "ko"
    return "Япония", "ja"


class AniListCatalogProvider(BaseMediaProvider):
    """Metadata catalog backed by AniList GraphQL API + Ani.zip cross-ID & episode mapper."""

    provider_key = "anilist_catalog"
    display_name = "AniList + Ani.zip (Anime)"
    is_metadata_only = True

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        api_url: str = DEFAULT_ANILIST_URL,
        anizip_url: str = DEFAULT_ANIZIP_URL,
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_url = api_url.rstrip("/")
        self.anizip_url = anizip_url.rstrip("/")
        # Bounded ARM64-safe in-memory LRU cache for Ani.zip mappings
        self._anizip_cache: OrderedDict[int, dict[str, Any]] = OrderedDict()

    def _candidate_endpoints(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        cfg = config or {}
        urls: list[str] = []
        primary = (base_url or cfg.get("api_url") or self.api_url or DEFAULT_ANILIST_URL).strip()
        if primary:
            urls.append(primary)
        for fb in cfg.get("fallback_urls") or []:
            s = str(fb or "").strip()
            if s and s not in urls:
                urls.append(s)
        return urls or [DEFAULT_ANILIST_URL]

    async def _graphql(
        self,
        query: str,
        variables: dict[str, Any],
        *,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        last_exc: Exception | None = None
        try:
            for endpoint in self._candidate_endpoints(base_url, config):
                try:
                    resp = await client.post(
                        endpoint,
                        json={"query": query, "variables": variables},
                        headers={"Accept": "application/json", "Content-Type": "application/json"},
                        timeout=timeout,
                    )
                    if resp.status_code >= 500 or resp.status_code == 429:
                        last_exc = ProviderError(f"AniList HTTP {resp.status_code}")
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    if isinstance(payload, dict) and payload.get("errors") and not payload.get("data"):
                        last_exc = ProviderError(str(payload["errors"][0].get("message") or "GraphQL error"))
                        continue
                    return payload if isinstance(payload, dict) else {}
                except Exception as exc:
                    last_exc = exc
                    continue
        finally:
            if owns:
                await client.aclose()
        if last_exc:
            raise ProviderError(f"AniList GraphQL request failed: {last_exc}") from last_exc
        return {}

    async def fetch_anizip_mapping(
        self,
        anilist_id: int,
        *,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch Ani.zip cross-ID mappings (mal/imdb/tmdb/thetvdb) and episode titles."""
        cached = self._anizip_cache.get(anilist_id)
        if cached is not None:
            self._anizip_cache.move_to_end(anilist_id)
            return cached

        cfg = config or {}
        endpoint = str(cfg.get("anizip_url") or self.anizip_url or DEFAULT_ANIZIP_URL).strip()
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(
                endpoint,
                params={"anilist_id": int(anilist_id)},
                headers={"Accept": "application/json"},
                timeout=6.0,
            )
            if resp.status_code >= 400:
                return {}
            data = resp.json()
            if not isinstance(data, dict):
                return {}
            self._anizip_cache[anilist_id] = data
            while len(self._anizip_cache) > 128:
                self._anizip_cache.popitem(last=False)
            return data
        except Exception as exc:
            logger.debug("Ani.zip mapping lookup failed for anilist_id=%s: %s", anilist_id, exc)
            return {}
        finally:
            if owns:
                await client.aclose()

    def _dto_from_media(
        self,
        item: dict[str, Any],
        *,
        anizip: dict[str, Any] | None = None,
    ) -> MediaTitleDTO | None:
        al_id = item.get("id")
        if not al_id:
            return None
        al_id_int = int(al_id)
        titles_obj = item.get("title") or {}
        english = str(titles_obj.get("english") or "").strip() or None
        romaji = str(titles_obj.get("romaji") or "").strip() or None
        native = str(titles_obj.get("native") or "").strip() or None
        anizip_titles = (anizip or {}).get("titles") if isinstance(anizip, dict) else None
        ru_title = None
        if isinstance(anizip_titles, dict):
            ru_title = str(anizip_titles.get("ru") or "").strip() or None
        main_title = ru_title or english or romaji or native or f"AniList #{al_id_int}"

        fmt = str(item.get("format") or "TV").upper()
        is_movie = fmt == "MOVIE"
        origin = str(item.get("countryOfOrigin") or "JP").upper()
        country_label, orig_lang = _country_label_for_origin(origin)
        content_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = (
            "DONGHUA" if origin == "CN" else "ANIME"
        )
        content_type: Literal["MOVIE", "SERIES"] = "MOVIE" if is_movie else "SERIES"

        sd = item.get("startDate") or {}
        year = int(item.get("seasonYear") or sd.get("year") or 2024)
        release_date = _format_start_date(sd)
        avg_score = item.get("averageScore")
        rating = round(float(avg_score) / 10.0, 1) if avg_score else 0.0
        popularity = float(item.get("popularity") or 0.0)
        duration_min = int(item.get("duration") or (100 if is_movie else 24))
        episodes_total = int(item.get("episodes") or (1 if is_movie else 0))

        cover = item.get("coverImage") or {}
        poster_url = cover.get("extraLarge") or cover.get("large") or None
        backdrop_url = item.get("bannerImage") or poster_url
        genres = [str(g).strip() for g in (item.get("genres") or []) if str(g).strip()]
        desc = _strip_html(item.get("description"))

        # Relations / sequels summary appended cleanly when present
        relations_data = ((item.get("relations") or {}).get("edges") or []) if isinstance(item.get("relations"), dict) else []
        sequel_names: list[str] = []
        for edge in relations_data:
            rel_type = str(edge.get("relationType") or "").upper()
            if rel_type in ("SEQUEL", "PREQUEL"):
                node = edge.get("node") or {}
                nt = node.get("title") or {}
                label = nt.get("english") or nt.get("romaji")
                if label:
                    sequel_names.append(f"{rel_type.title()}: {label}")
        if sequel_names and len(desc) < 600:
            desc = (desc + "\n" if desc else "") + "Связанные тайтлы: " + "; ".join(sequel_names[:4])

        # Cross-IDs from AniList + Ani.zip
        ext_ids: dict[str, Any] = {"anilist_id": al_id_int}
        if item.get("idMal"):
            ext_ids["mal_id"] = int(item["idMal"])

        mappings = (anizip or {}).get("mappings") if isinstance(anizip, dict) else None
        if isinstance(mappings, dict):
            if mappings.get("mal_id") and not ext_ids.get("mal_id"):
                try:
                    ext_ids["mal_id"] = int(mappings["mal_id"])
                except (TypeError, ValueError):
                    pass
            if mappings.get("imdb_id"):
                ext_ids["imdb_id"] = str(mappings["imdb_id"]).strip()
            if mappings.get("themoviedb_id"):
                try:
                    ext_ids["tmdb_id"] = int(mappings["themoviedb_id"])
                    ext_ids["tmdb_media_type"] = "movie" if is_movie else "tv"
                except (TypeError, ValueError):
                    pass
            if mappings.get("thetvdb_id"):
                try:
                    ext_ids["thetvdb_id"] = int(mappings["thetvdb_id"])
                except (TypeError, ValueError):
                    pass

        title_id = f"ttl_anilist_{al_id_int}"
        episodes_list: list[EpisodeDTO] = []
        today_iso = utc_today_iso()
        anizip_eps = (anizip or {}).get("episodes") if isinstance(anizip, dict) else None
        if not is_movie and isinstance(anizip_eps, dict):
            parsed_by_se: dict[tuple[int, int], tuple[str, dict[str, Any]]] = {}
            for k, v in anizip_eps.items():
                if not isinstance(v, dict):
                    continue
                s_raw = v.get("seasonNumber")
                if s_raw is not None:
                    try:
                        s_num = max(0, int(s_raw))
                    except (TypeError, ValueError):
                        s_num = 0 if str(k).upper().startswith("S") else 1
                else:
                    s_num = 0 if str(k).upper().startswith("S") else 1
                ep_num_raw = v.get("episodeNumber") or v.get("episode") or k
                if not str(ep_num_raw).isdigit():
                    continue
                ep_num = int(ep_num_raw)
                if ep_num <= 0:
                    continue
                air_raw = str(v.get("airDate") or v.get("airDateUtc") or "").strip()
                air_date = air_raw[:10] if len(air_raw) >= 10 else None
                if is_future_air_date(air_date, today_iso=today_iso):
                    continue
                se_key = (s_num, ep_num)
                if se_key not in parsed_by_se:
                    parsed_by_se[se_key] = (str(k), v)
            sorted_eps = sorted(
                parsed_by_se.items(),
                key=lambda item: release_episode_sort_key(item[0][0], item[0][1]),
            )
            for (s_num, ep_num), (_raw_k, ep_obj) in sorted_eps[:500]:
                ep_titles = ep_obj.get("title") if isinstance(ep_obj.get("title"), dict) else {}
                ep_name = (
                    str(ep_titles.get("ru") or ep_titles.get("en") or ep_titles.get("x-jat") or "").strip()
                    or f"Серия {ep_num}"
                )
                runtime_min = int(ep_obj.get("runtime") or ep_obj.get("length") or duration_min or 24)
                air_raw = str(ep_obj.get("airDate") or ep_obj.get("airDateUtc") or "").strip()
                air_date = air_raw[:10] if len(air_raw) >= 10 else None
                episodes_list.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s{s_num:02d}_e{ep_num:02d}",
                        season_number=s_num,
                        episode_number=ep_num,
                        title=ep_name[:180],
                        subtitle=None,
                        duration_sec=max(60, runtime_min * 60),
                        air_date=air_date,
                        external_episode_id=f"anilist:{al_id_int}:{s_num}:{ep_num}",
                        available_audio=[AudioTrackDTO("Оригинал", "Japanese (Original)", "ORIGINAL", orig_lang)],
                    )
                )
        elif not is_movie:
            next_air = item.get("nextAiringEpisode") if isinstance(item.get("nextAiringEpisode"), dict) else {}
            next_ep_num = int(next_air.get("episode") or 0) if next_air else 0
            aired_eps = max(0, next_ep_num - 1) if next_ep_num > 0 else episodes_total
            for ep_num in range(1, min(aired_eps, 500) + 1):
                episodes_list.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s01_e{ep_num:02d}",
                        season_number=1,
                        episode_number=ep_num,
                        title=f"Серия {ep_num}",
                        subtitle=None,
                        duration_sec=max(60, duration_min * 60),
                        external_episode_id=f"anilist:{al_id_int}:1:{ep_num}",
                        available_audio=[AudioTrackDTO("Оригинал", "Japanese (Original)", "ORIGINAL", orig_lang)],
                    )
                )

        real_seasons = {ep.season_number for ep in episodes_list if ep.season_number > 0}
        return MediaTitleDTO(
            title_id=title_id,
            type=content_type,
            content_kind=content_kind,
            title=main_title,
            original_title=english or romaji or native,
            romaji_title=romaji,
            year=year,
            duration_minutes=duration_min,
            seasons_count=0 if is_movie else max(1, len(real_seasons)),
            country_label=country_label,
            genres_label=", ".join(genres[:4]) if genres else "Аниме",
            rating=rating,
            short_tagline=genres[0] if genres else "Аниме",
            short_description=desc[:900],
            series_status=_map_status(item.get("status")),
            poster_source_url=poster_url,
            backdrop_source_url=backdrop_url,
            external_id=str(al_id_int),
            external_ids=ext_ids,
            original_language=orig_lang,
            release_date=release_date,
            vote_count=int(popularity / 10) if popularity else 0,
            popularity=popularity,
            episodes=episodes_list,
        )

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if content_kind and content_kind.upper() not in ("ALL", "ANIME", "DONGHUA", "MOVIE"):
            return []
        per_page = clamp_catalog_limit(limit)
        variables: dict[str, Any] = {
            "page": max(1, int(page)),
            "perPage": per_page,
            "sort": ["TRENDING_DESC", "POPULARITY_DESC"],
        }
        year_filter = (config or {}).get("year")
        if year_filter:
            variables["seasonYear"] = int(year_filter)
        payload = await self._graphql(
            _ANILIST_CATALOG_QUERY,
            variables,
            base_url=base_url,
            config=config,
        )
        media_items = (((payload.get("data") or {}).get("Page") or {}).get("media") or [])
        out: list[MediaTitleDTO] = []
        for item in media_items:
            if not isinstance(item, dict):
                continue
            dto = self._dto_from_media(item)
            if dto is None:
                continue
            if content_kind and content_kind.upper() == "DONGHUA" and dto.content_kind != "DONGHUA":
                continue
            out.append(dto)
        return out[:per_page]

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        q = (query or "").strip()
        if not q:
            return []
        per_page = clamp_catalog_limit(limit)
        payload = await self._graphql(
            _ANILIST_CATALOG_QUERY,
            {"page": 1, "perPage": per_page, "search": q, "sort": ["SEARCH_MATCH", "POPULARITY_DESC"]},
            base_url=base_url,
            config=config,
        )
        media_items = (((payload.get("data") or {}).get("Page") or {}).get("media") or [])
        out: list[MediaTitleDTO] = []
        for item in media_items:
            if not isinstance(item, dict):
                continue
            dto = self._dto_from_media(item)
            if dto is not None:
                out.append(dto)
        return out[:per_page]

    async def get_title_details(
        self,
        external_id: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> MediaTitleDTO | None:
        raw = str(external_id or "").strip().removeprefix("al:")
        if not raw.isdigit():
            return None
        al_id = int(raw)
        payload = await self._graphql(_ANILIST_DETAIL_QUERY, {"id": al_id}, config=config)
        media = (payload.get("data") or {}).get("Media")
        if not isinstance(media, dict):
            return None
        anizip = await self.fetch_anizip_mapping(al_id, config=config)
        return self._dto_from_media(media, anizip=anizip)

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("AniListCatalogProvider supplies metadata only")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            items = await self.fetch_catalog("ANIME", limit=1, page=1, base_url=base_url, config=config)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"AniList GraphQL доступен ({ping_ms} мс, получено {len(items)})",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка подключения к AniList: {exc}",
            }
