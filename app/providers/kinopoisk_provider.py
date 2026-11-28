"""Kinopoisk Unofficial API v2.2 catalog provider (X-API-KEY + 500 req/day quota guard)."""
from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any, Literal

import httpx

from app.core.beacon_bridge import beacon_bridge
from app.providers.base import (
    BaseMediaProvider,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    clamp_catalog_limit,
)

logger = logging.getLogger("beacon.provider.kinopoisk")

DEFAULT_KINOPOISK_API_BASE = "https://kinopoiskapiunofficial.tech/api"
DEFAULT_DAILY_QUOTA_LIMIT = 500


def _infer_kind_and_type(
    raw_type: str | None,
    genres: list[str],
    countries: list[str],
) -> tuple[Literal["MOVIE", "SERIES"], Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]]:
    t = str(raw_type or "FILM").upper()
    is_series = t in ("TV_SERIES", "MINI_SERIES", "TV_SHOW")
    ctype: Literal["MOVIE", "SERIES"] = "SERIES" if is_series else "MOVIE"
    genres_cf = " ".join(genres).casefold()
    countries_cf = " ".join(countries).casefold()

    if "аниме" in genres_cf or "anime" in genres_cf:
        if "китай" in countries_cf or "china" in countries_cf:
            return ctype, "DONGHUA"
        return ctype, "ANIME"
    if is_series and any(c in countries_cf for c in ("корея", "япония", "китай", "korea", "japan", "china")):
        return "SERIES", "DORAMA"
    return ctype, ("SERIES" if is_series else "MOVIE")


def _infer_lang_from_countries(countries: list[str], kind: str) -> str:
    joined = " ".join(countries).casefold()
    if kind == "ANIME":
        return "ja"
    if kind == "DONGHUA":
        return "zh"
    if "россия" in joined or "ссср" in joined or "беларусь" in joined:
        return "ru"
    if "корея" in joined:
        return "ko"
    if "япония" in joined:
        return "ja"
    if "китай" in joined:
        return "zh"
    if "франция" in joined:
        return "fr"
    if "германия" in joined:
        return "de"
    if "испания" in joined:
        return "es"
    if "турция" in joined:
        return "tr"
    return "en"


class KinopoiskCatalogProvider(BaseMediaProvider):
    """Optional Russian-language catalog via Kinopoisk Unofficial API with 500 req/day budget."""

    provider_key = "kinopoisk_catalog"
    display_name = "Kinopoisk Unofficial (RU Каталог)"
    is_metadata_only = True

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        api_base: str = DEFAULT_KINOPOISK_API_BASE,
        daily_limit: int = DEFAULT_DAILY_QUOTA_LIMIT,
    ) -> None:
        super().__init__(http_client=http_client)
        self.api_base = api_base.rstrip("/")
        self.daily_limit = max(1, int(daily_limit))
        self._quota_day: str = self._today_utc()
        self._requests_today: int = 0

    @staticmethod
    def _today_utc() -> str:
        return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")

    def _roll_quota_day(self) -> None:
        today = self._today_utc()
        if today != self._quota_day:
            self._quota_day = today
            self._requests_today = 0

    def _consume_quota(self, config: dict[str, Any] | None = None) -> None:
        self._roll_quota_day()
        cfg = config or {}
        eff_limit = max(1, int(cfg.get("daily_limit") or self.daily_limit))
        if self._requests_today >= eff_limit:
            raise ProviderError(
                f"Достигнут суточный лимит Kinopoisk API ({self._requests_today}/{eff_limit} запросов)"
            )
        self._requests_today += 1

    def get_quota_status(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        self._roll_quota_day()
        eff_limit = max(1, int((config or {}).get("daily_limit") or self.daily_limit))
        return {
            "quota_day": self._quota_day,
            "requests_used": self._requests_today,
            "daily_limit": eff_limit,
            "remaining": max(0, eff_limit - self._requests_today),
        }

    def capabilities_status(self) -> dict[str, Any]:
        return self.get_quota_status()

    def _resolve_api_key(self, config: dict[str, Any] | None = None) -> str:
        cfg = config or {}
        key = str(cfg.get("api_key") or cfg.get("token") or "").strip()
        if key and key != "***MASKED***":
            return key
        return str(beacon_bridge.secret("KINOPOISK_API_KEY") or "").strip()

    def _candidate_bases(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[str]:
        cfg = config or {}
        bases: list[str] = []
        primary = (base_url or cfg.get("api_base") or self.api_base or DEFAULT_KINOPOISK_API_BASE).strip().rstrip("/")
        if primary:
            bases.append(primary)
        for fb in cfg.get("fallback_urls") or []:
            s = str(fb or "").strip().rstrip("/")
            if s and s not in bases:
                bases.append(s)
        return bases or [DEFAULT_KINOPOISK_API_BASE]

    async def _request_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        api_key = self._resolve_api_key(config)
        if not api_key:
            raise ProviderError("Не указан X-API-KEY для Kinopoisk Unofficial API")
        self._consume_quota(config)

        client = self._require_http_client(config)
        owns = self._owns_http_client(client)
        last_exc: Exception | None = None
        try:
            for base in self._candidate_bases(base_url, config):
                try:
                    resp = await client.get(
                        f"{base}/{path.lstrip('/')}",
                        params=params,
                        headers={
                            "X-API-KEY": api_key,
                            "Accept": "application/json",
                        },
                        timeout=timeout,
                    )
                    if resp.status_code == 401:
                        raise ProviderError("Неверный X-API-KEY Kinopoisk API (HTTP 401)")
                    if resp.status_code == 402:
                        raise ProviderError("Превышен суточный лимит Kinopoisk API (HTTP 402)")
                    if resp.status_code >= 500 or resp.status_code == 429:
                        last_exc = ProviderError(f"Kinopoisk HTTP {resp.status_code}")
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    return data if isinstance(data, dict) else {}
                except ProviderError:
                    raise
                except Exception as exc:
                    last_exc = exc
                    continue
        finally:
            if owns:
                await client.aclose()
        if last_exc:
            raise ProviderError(f"Kinopoisk request failed: {last_exc}") from last_exc
        return {}

    def _dto_from_film(self, item: dict[str, Any]) -> MediaTitleDTO | None:
        kp_id_raw = item.get("kinopoiskId") or item.get("filmId")
        if not kp_id_raw:
            return None
        try:
            kp_id = int(kp_id_raw)
        except (TypeError, ValueError):
            return None

        title_ru = str(item.get("nameRu") or "").strip()
        title_en = str(item.get("nameEn") or "").strip()
        title_orig = str(item.get("nameOriginal") or "").strip()
        main_title = title_ru or title_en or title_orig or f"Кинопоиск #{kp_id}"
        orig_title = title_orig or title_en or None

        genres = [
            str(g.get("genre") if isinstance(g, dict) else g).strip()
            for g in (item.get("genres") or [])
            if g
        ]
        countries = [
            str(c.get("country") if isinstance(c, dict) else c).strip()
            for c in (item.get("countries") or [])
            if c
        ]
        ctype, ckind = _infer_kind_and_type(item.get("type"), genres, countries)
        orig_lang = _infer_lang_from_countries(countries, ckind)

        year_raw = item.get("year")
        try:
            year = int(str(year_raw)[:4]) if year_raw else 2024
        except (TypeError, ValueError):
            year = 2024

        rating_raw = item.get("ratingKinopoisk") or item.get("ratingImdb") or item.get("rating") or 0.0
        try:
            rating = round(float(str(rating_raw).replace("%", "")), 1)
            if rating > 10.0:
                rating = round(rating / 10.0, 1)
        except (TypeError, ValueError):
            rating = 0.0

        votes = int(item.get("ratingKinopoiskVoteCount") or item.get("ratingVoteCount") or 0)
        duration = int(item.get("filmLength") or (45 if ctype == "SERIES" else 110))
        poster = item.get("posterUrlPreview") or item.get("posterUrl") or None
        backdrop = item.get("coverUrl") or item.get("posterUrl") or poster

        ext_ids: dict[str, Any] = {"kp_id": kp_id}
        if item.get("imdbId"):
            ext_ids["imdb_id"] = str(item["imdbId"]).strip()

        return MediaTitleDTO(
            title_id=f"ttl_kp_{kp_id}",
            type=ctype,
            content_kind=ckind,
            title=main_title,
            original_title=orig_title,
            year=year,
            duration_minutes=duration,
            seasons_count=1 if ctype == "SERIES" else 0,
            country_label=", ".join(countries[:3]) if countries else "Россия",
            genres_label=", ".join(genres[:4]) if genres else ("Сериал" if ctype == "SERIES" else "Фильм"),
            rating=rating,
            short_tagline=str(item.get("slogan") or (genres[0] if genres else "")).strip()[:160],
            short_description=str(item.get("description") or item.get("shortDescription") or "").strip()[:900],
            series_status="ONGOING" if item.get("completed") is False else "COMPLETED",
            poster_source_url=poster,
            backdrop_source_url=backdrop,
            external_id=str(kp_id),
            external_ids=ext_ids,
            original_language=orig_lang,
            vote_count=votes,
            popularity=float(votes / 100.0) if votes else rating * 5.0,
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
        if not self._resolve_api_key(config):
            return []
        per_page = clamp_catalog_limit(limit)
        col_type = "TOP_POPULAR_ALL"
        if content_kind and content_kind.upper() == "MOVIE":
            col_type = "TOP_POPULAR_MOVIES"
        elif content_kind and content_kind.upper() == "SERIES":
            col_type = "POPULAR_SERIES"

        data = await self._request_json(
            "v2.2/films/collections",
            params={"type": col_type, "page": max(1, int(page))},
            base_url=base_url,
            config=config,
        )
        items = data.get("items") or []
        out: list[MediaTitleDTO] = []
        for film in items:
            if not isinstance(film, dict):
                continue
            dto = self._dto_from_film(film)
            if dto is not None:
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
        if not q or not self._resolve_api_key(config):
            return []
        per_page = clamp_catalog_limit(limit)
        data = await self._request_json(
            "v2.1/films/search-by-keyword",
            params={"keyword": q, "page": 1},
            base_url=base_url,
            config=config,
        )
        items = data.get("films") or data.get("items") or []
        out: list[MediaTitleDTO] = []
        for film in items:
            if not isinstance(film, dict):
                continue
            dto = self._dto_from_film(film)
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
        raw = str(external_id or "").strip()
        if not raw.isdigit() or not self._resolve_api_key(config):
            return None
        data = await self._request_json(f"v2.2/films/{int(raw)}", config=config)
        if not data:
            return None
        return self._dto_from_film(data)

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("KinopoiskCatalogProvider supplies metadata only")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        if not self._resolve_api_key(config):
            return {
                "ok": False,
                "ping_ms": 0,
                "message": "Укажите X-API-KEY в настройках источника (или KINOPOISK_API_KEY в секретах)",
            }
        try:
            items = await self.fetch_catalog(None, limit=1, page=1, base_url=base_url, config=config)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            quota = self.get_quota_status(config)
            return {
                "ok": True,
                "ping_ms": ping_ms,
                "quota": quota,
                "message": (
                    f"Kinopoisk API доступен ({ping_ms} мс, получено {len(items)}, "
                    f"лимит {quota['requests_used']}/{quota['daily_limit']}/сутки)"
                ),
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {
                "ok": False,
                "ping_ms": ping_ms,
                "message": f"Ошибка Kinopoisk API: {exc}",
            }
