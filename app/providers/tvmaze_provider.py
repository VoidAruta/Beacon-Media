"""TVmaze free REST API provider (series catalog, episode schedules, IMDb/TheTVDB IDs)."""
from __future__ import annotations

import logging
import re
import time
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

logger = logging.getLogger("beacon.provider.tvmaze")

DEFAULT_TVMAZE_URL = "https://api.tvmaze.com"
_HTML_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")

_WEEKDAY_MAP = {
    "monday": 1,
    "tuesday": 2,
    "wednesday": 3,
    "thursday": 4,
    "friday": 5,
    "saturday": 6,
    "sunday": 7,
}

_LANG_MAP = {
    "english": "en",
    "russian": "ru",
    "japanese": "ja",
    "korean": "ko",
    "chinese": "zh",
    "french": "fr",
    "german": "de",
    "spanish": "es",
    "italian": "it",
    "turkish": "tr",
}


def _clean_summary(text: str | None) -> str:
    if not text:
        return ""
    return _SPACE_RE.sub(" ", _HTML_RE.sub(" ", str(text))).strip()


def _parse_year(date_str: str | None, default: int = 2024) -> int:
    if not date_str:
        return default
    m = re.match(r"(\d{4})", str(date_str))
    return int(m.group(1)) if m else default


def _map_status(raw: str | None) -> Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"]:
    s = str(raw or "").strip().lower()
    if s == "running":
        return "ONGOING"
    if s in ("in development", "to be determined"):
        return "ANNOUNCED"
    return "COMPLETED"


class TVmazeCatalogProvider(BaseMediaProvider):
    """Free REST series & airing schedule provider backed by https://api.tvmaze.com."""

    provider_key = "tvmaze_catalog"
    display_name = "TVmaze (Сериалы и расписание)"
    is_metadata_only = True

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        api_base: str = DEFAULT_TVMAZE_URL,
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_base = api_base.rstrip("/")

    def _candidate_bases(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        cfg = config or {}
        bases: list[str] = []
        primary = (base_url or cfg.get("api_base") or self.api_base or DEFAULT_TVMAZE_URL).strip().rstrip("/")
        if primary:
            bases.append(primary)
        for fb in cfg.get("fallback_urls") or []:
            s = str(fb or "").strip().rstrip("/")
            if s and s not in bases:
                bases.append(s)
        return bases or [DEFAULT_TVMAZE_URL]

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> Any:
        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        last_exc: Exception | None = None
        try:
            for base in self._candidate_bases(base_url, config):
                try:
                    resp = await client.get(
                        f"{base}/{path.lstrip('/')}",
                        params=params,
                        headers={"Accept": "application/json"},
                        timeout=timeout,
                    )
                    if resp.status_code == 404:
                        return None
                    if resp.status_code >= 500 or resp.status_code == 429:
                        last_exc = ProviderError(f"TVmaze HTTP {resp.status_code}")
                        continue
                    resp.raise_for_status()
                    return resp.json()
                except Exception as exc:
                    last_exc = exc
                    continue
        finally:
            if owns:
                await client.aclose()
        if last_exc:
            raise ProviderError(f"TVmaze request failed: {last_exc}") from last_exc
        return None

    def _dto_from_show(self, show: dict[str, Any]) -> MediaTitleDTO | None:
        show_id = show.get("id")
        if not show_id:
            return None
        sid = int(show_id)
        name = str(show.get("name") or f"TVmaze #{sid}").strip()
        premiered = str(show.get("premiered") or "").strip() or None
        year = _parse_year(premiered, 2024)
        genres = [str(g).strip() for g in (show.get("genres") or []) if str(g).strip()]
        raw_lang = str(show.get("language") or "English").strip().lower()
        orig_lang = _LANG_MAP.get(raw_lang, "en")

        network = show.get("network") or show.get("webChannel") or {}
        country_obj = network.get("country") if isinstance(network, dict) else None
        country_name = str((country_obj or {}).get("name") or "США")
        country_code = str((country_obj or {}).get("code") or "").upper()

        content_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = "SERIES"
        show_type = str(show.get("type") or "").lower()
        if show_type == "animation" and (orig_lang == "ja" or country_code == "JP"):
            content_kind = "ANIME"
        elif country_code in ("KR", "JP", "CN") and orig_lang in ("ko", "ja", "zh"):
            content_kind = "DORAMA"

        rating_obj = show.get("rating") or {}
        rating = round(float(rating_obj.get("average") or 0.0), 1)
        weight = float(show.get("weight") or 0.0)
        runtime = int(show.get("averageRuntime") or show.get("runtime") or 45)

        img = show.get("image") or {}
        poster_url = img.get("original") or img.get("medium") or None

        sched = show.get("schedule") or {}
        days = sched.get("days") or []
        air_day: int | None = None
        if isinstance(days, list) and days:
            air_day = _WEEKDAY_MAP.get(str(days[0]).strip().lower())

        externals = show.get("externals") or {}
        ext_ids: dict[str, Any] = {"tvmaze_id": sid}
        if externals.get("imdb"):
            ext_ids["imdb_id"] = str(externals["imdb"]).strip()
        if externals.get("thetvdb"):
            try:
                ext_ids["thetvdb_id"] = int(externals["thetvdb"])
            except (TypeError, ValueError):
                pass

        title_id = f"ttl_tvmaze_{sid}"
        episodes_list: list[EpisodeDTO] = []
        seasons_seen: set[int] = set()
        seen_se: set[tuple[int, int]] = set()
        today_iso = utc_today_iso()
        embedded = show.get("_embedded") or {}
        raw_eps = embedded.get("episodes") if isinstance(embedded, dict) else None
        if isinstance(raw_eps, list):
            for ep in raw_eps[:500]:
                if not isinstance(ep, dict):
                    continue
                s_num = int(ep.get("season") if ep.get("season") is not None else 1)
                e_num = int(ep.get("number") or 0)
                if e_num <= 0 or (s_num, e_num) in seen_se:
                    continue
                ep_air = str(ep.get("airdate") or "").strip() or None
                if is_future_air_date(ep_air, today_iso=today_iso):
                    continue
                seen_se.add((s_num, e_num))
                if s_num > 0:
                    seasons_seen.add(s_num)
                ep_dur = int(ep.get("runtime") or runtime or 45)
                episodes_list.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s{s_num:02d}_e{e_num:02d}",
                        season_number=s_num,
                        episode_number=e_num,
                        title=str(ep.get("name") or f"Серия {e_num}")[:180],
                        subtitle=None,
                        duration_sec=max(60, ep_dur * 60),
                        air_date=ep_air,
                        external_episode_id=f"tvmaze:{sid}:{s_num}:{e_num}",
                        available_audio=[AudioTrackDTO("Оригинал", raw_lang.title() or "Original", "ORIGINAL", orig_lang)],
                    )
                )
            episodes_list.sort(key=lambda ep: release_episode_sort_key(ep.season_number, ep.episode_number))

        next_ep_at: str | None = None
        next_ep = embedded.get("nextepisode") if isinstance(embedded, dict) else None
        if isinstance(next_ep, dict) and next_ep.get("airstamp"):
            next_ep_at = str(next_ep["airstamp"])

        return MediaTitleDTO(
            title_id=title_id,
            type="SERIES",
            content_kind=content_kind,
            title=name,
            original_title=name,
            year=year,
            duration_minutes=runtime,
            seasons_count=max(1, len(seasons_seen)) if seasons_seen else 1,
            country_label=country_name,
            genres_label=", ".join(genres[:4]) if genres else "Сериал",
            rating=rating,
            short_tagline=genres[0] if genres else "Сериал",
            short_description=_clean_summary(show.get("summary"))[:900],
            series_status=_map_status(show.get("status")),
            air_day_of_week=air_day,
            next_episode_at=next_ep_at,
            poster_source_url=poster_url,
            backdrop_source_url=poster_url,
            external_id=str(sid),
            external_ids=ext_ids,
            original_language=orig_lang,
            release_date=premiered,
            vote_count=int(weight * 5),
            popularity=weight,
            episodes=episodes_list,
        )

    async def fetch_schedule(
        self,
        *,
        country: str | None = None,
        date: str | None = None,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch TVmaze airing schedule entries (series + episode airdate)."""
        params: dict[str, Any] = {}
        if country:
            params["country"] = country
        if date:
            params["date"] = date
        path = "schedule" if country else "schedule/web"
        data = await self._get_json(path, params=params, base_url=base_url, config=config)
        return data if isinstance(data, list) else []

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if content_kind and content_kind.upper() == "MOVIE":
            return []
        per_page = clamp_catalog_limit(limit)
        raw = await self._get_json(
            "shows",
            params={"page": max(0, int(page) - 1)},
            base_url=base_url,
            config=config,
        )
        if not isinstance(raw, list):
            return []
        # Sort by TVmaze popularity weight desc so fresh/popular series surface first
        raw_sorted = sorted(
            [s for s in raw if isinstance(s, dict)],
            key=lambda s: float(s.get("weight") or 0.0),
            reverse=True,
        )
        out: list[MediaTitleDTO] = []
        for show in raw_sorted:
            dto = self._dto_from_show(show)
            if dto is None:
                continue
            if content_kind and content_kind.upper() not in ("ALL", "SERIES") and dto.content_kind != content_kind.upper():
                continue
            out.append(dto)
            if len(out) >= per_page:
                break
        return out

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
        raw = await self._get_json(
            "search/shows",
            params={"q": q},
            base_url=base_url,
            config=config,
        )
        if not isinstance(raw, list):
            return []
        out: list[MediaTitleDTO] = []
        for entry in raw:
            show = entry.get("show") if isinstance(entry, dict) else None
            if not isinstance(show, dict):
                continue
            dto = self._dto_from_show(show)
            if dto is not None:
                out.append(dto)
            if len(out) >= per_page:
                break
        return out

    async def get_title_details(
        self,
        external_id: str,
        *,
        config: dict[str, Any] | None = None,
    ) -> MediaTitleDTO | None:
        raw_id = str(external_id or "").strip()
        if not raw_id.isdigit():
            return None
        show = await self._get_json(
            f"shows/{int(raw_id)}",
            params={"embed[]": ["episodes", "nextepisode"]},
            config=config,
        )
        if not isinstance(show, dict):
            return None
        return self._dto_from_show(show)

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("TVmazeCatalogProvider supplies metadata only")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            items = await self.search_catalog("Breaking Bad", limit=1, base_url=base_url, config=config)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "message": f"TVmaze API доступен ({ping_ms} мс, найдено {len(items)})",
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка подключения к TVmaze: {exc}",
            }
