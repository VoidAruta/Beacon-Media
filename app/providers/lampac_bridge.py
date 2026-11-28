"""HTTP bridge client for external Lampac NextGen instances."""
from __future__ import annotations

import logging
import time
from typing import Any, Literal

import httpx

from app.providers.base import (
    AudioTrackDTO,
    BaseMediaProvider,
    EpisodeDTO,
    IncompatibleCodecError,
    MAX_CATALOG_BATCH_LIMIT,
    MediaTitleDTO,
    PlaybackContextDTO,
    ProviderError,
    ResolvedStreamDTO,
    StreamNotFoundError,
    clamp_catalog_limit,
    detect_audio_metadata,
    extract_resolution_height,
    has_russian_audio_marker,
    is_tv_incompatible_release,
    make_safe_title_id,
)

logger = logging.getLogger("beacon.provider.lampac_bridge")


class LampacBridgeProvider(BaseMediaProvider):
    """Thin JSON HTTP client for a separate Lampac NextGen service, proxied via /proxy/hls."""

    provider_key = "lampac_bridge"
    display_name = "Lampac Bridge"

    def _normalize_entries(self, payload: Any) -> list[dict[str, Any]]:
        """Normalize common Lampac /lite/* and /api/* JSON shapes into uniform stream dicts."""
        raw_items: list[dict[str, Any]] = []
        if isinstance(payload, list):
            raw_items = [x for x in payload if isinstance(x, dict)]
        elif isinstance(payload, dict):
            for key in ("streams", "results", "channels", "data", "items"):
                val = payload.get(key)
                if isinstance(val, list):
                    raw_items.extend(x for x in val if isinstance(x, dict))
                    break
            if not raw_items and (payload.get("url") or payload.get("file") or payload.get("quality")):
                raw_items = [payload]

        expanded: list[dict[str, Any]] = []
        for item in raw_items:
            voice = str(
                item.get("translate")
                or item.get("voice")
                or item.get("title")
                or item.get("name")
                or "Русский"
            ).strip()
            codec = str(item.get("codec") or item.get("videotype") or "")
            headers = item.get("headers") if isinstance(item.get("headers"), dict) else {}

            q_map = item.get("quality") if isinstance(item.get("quality"), dict) else (
                item.get("streams") if isinstance(item.get("streams"), dict) else None
            )
            if isinstance(q_map, dict) and q_map:
                for q_label, q_url in q_map.items():
                    if isinstance(q_url, str) and q_url.strip():
                        expanded.append(
                            {
                                "url": q_url.strip(),
                                "label": f"{voice} {q_label} {codec}".strip(),
                                "voice": voice,
                                "height": extract_resolution_height(str(q_label), default=720),
                                "headers": headers,
                            }
                        )
                continue

            url = str(item.get("url") or item.get("file") or item.get("stream") or "").strip()
            if not url:
                continue
            q_raw = str(item.get("quality") or item.get("maxquality") or item.get("title") or "")
            expanded.append(
                {
                    "url": url,
                    "label": f"{voice} {q_raw} {codec}".strip(),
                    "voice": voice,
                    "height": extract_resolution_height(f"{q_raw} {url}", default=720),
                    "headers": headers,
                }
            )
        return expanded

    @staticmethod
    def _parse_catalog_cards(
        payload: Any,
        *,
        default_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
    ) -> list[MediaTitleDTO]:
        raw_items: list[dict[str, Any]] = []
        if isinstance(payload, list):
            raw_items = [x for x in payload if isinstance(x, dict)]
        elif isinstance(payload, dict):
            for key in ("results", "data", "items", "channels", "cards"):
                val = payload.get(key)
                if isinstance(val, list):
                    raw_items.extend(x for x in val if isinstance(x, dict))
                    break

        cards: list[MediaTitleDTO] = []
        seen_keys: set[str] = set()
        for idx, item in enumerate(raw_items):
            title = str(
                item.get("name")
                or item.get("title")
                or item.get("rusname")
                or ""
            ).strip()
            if not title:
                continue
            raw_url = str(item.get("url") or item.get("file") or item.get("stream") or "").lower()
            is_raw_stream_row = (
                (".m3u8" in raw_url or ".mp4" in raw_url)
                and (item.get("quality") is not None or item.get("translate") is not None)
                and not any(item.get(k) for k in ("poster", "img", "cover", "imdb_id", "kinopoisk_id", "kp_id", "tmdb_id", "year"))
            )
            if is_raw_stream_row:
                continue

            orig = item.get("original_title") or item.get("originalname") or item.get("engname")
            try:
                year = int(str(item.get("year") or item.get("relased") or "2024")[:4])
            except (TypeError, ValueError):
                year = 2024

            dedup_key = f"{title.casefold()}:{year}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            country = str(item.get("country") or item.get("countries") or "Мир")
            genre_raw = str(item.get("genre") or item.get("genres") or "").casefold()
            serial_flag = bool(item.get("serial") or str(item.get("type") or "").lower() in ("series", "tv", "serial"))

            mapped_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"]
            if default_kind in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"):
                mapped_kind = default_kind  # type: ignore[assignment]
            elif "anime" in genre_raw or "аниме" in genre_raw:
                mapped_kind = "ANIME"
            elif any(c in country.casefold() for c in ("корея", "korea", "япон", "japan", "китай", "china")) and serial_flag:
                mapped_kind = "DORAMA"
            else:
                mapped_kind = "SERIES" if serial_flag else "MOVIE"

            is_movie = mapped_kind == "MOVIE"
            ext_ids: dict[str, Any] = {}
            if item.get("imdb_id"):
                ext_ids["imdb_id"] = str(item["imdb_id"])
            kp_raw = item.get("kinopoisk_id") if item.get("kinopoisk_id") is not None else item.get("kp_id")
            if kp_raw is not None and str(kp_raw).isdigit():
                ext_ids["kp_id"] = int(kp_raw)
            if item.get("tmdb_id") is not None and str(item["tmdb_id"]).isdigit():
                ext_ids["tmdb_id"] = int(item["tmdb_id"])
                ext_ids["tmdb_media_type"] = "movie" if is_movie else "tv"

            raw_id = str(
                ext_ids.get("imdb_id")
                or ext_ids.get("kp_id")
                or ext_ids.get("tmdb_id")
                or f"{title}_{year}_{idx}"
            )
            title_id = make_safe_title_id("ttl_lampac_", raw_id)
            poster = item.get("poster") or item.get("img") or item.get("cover")
            desc = str(item.get("description") or item.get("about") or title).strip()
            try:
                rating = round(float(item.get("rating") or item.get("kp_rating") or 7.4), 1)
            except (TypeError, ValueError):
                rating = 7.4

            ep = (
                EpisodeDTO(
                    episode_id=f"ep_{title_id}_movie",
                    season_number=0,
                    episode_number=0,
                    title=title,
                    subtitle=None,
                    duration_sec=6000,
                    external_episode_id=f"lampac:{raw_id}:0:0",
                    available_audio=[AudioTrackDTO("Lampac", "Русская озвучка", "DUB", "ru")],
                )
                if is_movie
                else EpisodeDTO(
                    episode_id=f"ep_{title_id}_s01_e01",
                    season_number=1,
                    episode_number=1,
                    title="Серия 1",
                    subtitle=None,
                    duration_sec=2700,
                    external_episode_id=f"lampac:{raw_id}:1:1",
                    available_audio=[AudioTrackDTO("Lampac", "Русская озвучка", "DUB", "ru")],
                )
            )
            cards.append(
                MediaTitleDTO(
                    title_id=title_id,
                    external_id=f"lampac:{raw_id}",
                    type="MOVIE" if is_movie else "SERIES",
                    content_kind=mapped_kind,
                    title=title,
                    original_title=str(orig) if orig else None,
                    year=year,
                    duration_minutes=100 if is_movie else 45,
                    seasons_count=0 if is_movie else 1,
                    country_label=country,
                    genres_label=str(item.get("genre") or "Lampac"),
                    rating=rating,
                    short_tagline=(desc[:110] + "...") if len(desc) > 110 else desc,
                    short_description=desc,
                    poster_source_url=str(poster) if poster else None,
                    backdrop_source_url=str(poster) if poster else None,
                    tags=[("TOPIC", "FAMILY_STORIES"), ("ERA", "MODERN" if year >= 2005 else "CLASSIC")],
                    episodes=[ep],
                    external_ids=ext_ids,
                )
            )
            if len(cards) >= limit:
                break
        return cards

    async def fetch_catalog(
        self,
        content_kind: str | None = None,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        *,
        page: int = 1,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        cfg = config or {}
        cat_ep = str(cfg.get("catalog_endpoint") or "").strip()
        base = (base_url or str(cfg.get("lampac_url") or "")).strip().rstrip("/")
        if not base or not cat_ep:
            return []
        capped = clamp_catalog_limit(limit)
        if not cat_ep.startswith("/"):
            cat_ep = "/" + cat_ep
        params: dict[str, Any] = {"rjson": "true", "page": max(1, page)}
        if cfg.get("token"):
            params["token"] = str(cfg["token"])
        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(f"{base}{cat_ep}", params=params, timeout=5.0)
            if resp.status_code >= 400:
                return []
            kind_arg = content_kind if content_kind in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA") else None
            return self._parse_catalog_cards(resp.json(), default_kind=kind_arg, limit=capped)
        except Exception as exc:
            logger.warning("Lampac fetch_catalog failed: %s", exc)
            return []
        finally:
            if owns:
                await client.aclose()

    async def search_catalog(
        self,
        query: str,
        content_kind: str | None = None,
        *,
        limit: int = MAX_CATALOG_BATCH_LIMIT,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> list[MediaTitleDTO]:
        if len(query.strip()) < 2:
            return []
        cfg = config or {}
        base = (base_url or str(cfg.get("lampac_url") or "")).strip().rstrip("/")
        if not base:
            return []
        capped = clamp_catalog_limit(limit)
        ep = str(cfg.get("search_endpoint") or cfg.get("endpoint") or "/lite/rezka").strip()
        if not ep.startswith("/"):
            ep = "/" + ep
        params: dict[str, Any] = {
            "title": query.strip(),
            "search": query.strip(),
            "rjson": "true",
        }
        kind_up = (content_kind or "ALL").strip().upper()
        if kind_up == "MOVIE":
            params["serial"] = 0
        elif kind_up in ("SERIES", "DORAMA"):
            params["serial"] = 1
        if cfg.get("token"):
            params["token"] = str(cfg["token"])

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(
                f"{base}{ep}",
                params=params,
                headers={"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"},
                timeout=5.0,
            )
            if resp.status_code >= 400:
                return []
            kind_arg = kind_up if kind_up in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA") else None
            return self._parse_catalog_cards(resp.json(), default_kind=kind_arg, limit=capped)
        except Exception as exc:
            logger.warning("Lampac search_catalog failed: %s", exc)
            return []
        finally:
            if owns:
                await client.aclose()

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return []

    async def search(self, query: str) -> list[MediaTitleDTO]:
        return []

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        return []

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        raise StreamNotFoundError("LampacBridgeProvider requires PlaybackContextDTO")

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        base_url = (ctx.source_base_url or str(ctx.source_config.get("lampac_url") or "")).strip().rstrip("/")
        if not base_url:
            raise StreamNotFoundError("Не указан адрес инстанса Lampac (base_url)")

        endpoint = str(ctx.source_config.get("endpoint") or "/lite/rezka").strip()
        if not endpoint.startswith("/"):
            endpoint = "/" + endpoint
        target_url = f"{base_url}{endpoint}"

        params: dict[str, Any] = {
            "title": ctx.title,
            "year": ctx.year or "",
            "serial": 1 if ctx.content_type == "SERIES" else 0,
            "rjson": "true",
        }
        if ctx.original_title:
            params["original_title"] = ctx.original_title
        if ctx.content_type == "SERIES":
            params["s"] = max(1, ctx.season_number or 1)
            params["e"] = max(1, ctx.episode_number or 1)
        if ctx.external_ids:
            if ctx.external_ids.imdb_id:
                params["imdb_id"] = ctx.external_ids.imdb_id
            if ctx.external_ids.kp_id is not None:
                params["kinopoisk_id"] = ctx.external_ids.kp_id
            if ctx.external_ids.tmdb_id is not None:
                params["tmdb_id"] = ctx.external_ids.tmdb_id

        token = str(ctx.source_config.get("token") or "").strip()
        if token:
            params["token"] = token

        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        client = self._require_http_client(ctx.source_config)
        owns = self._owns_http_client(client)
        try:
            resp = await client.get(target_url, params=params, headers=headers)
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"Lampac auth error HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    retryable=False,
                )
            resp.raise_for_status()
            payload = resp.json()
        finally:
            if owns:
                await client.aclose()

        entries = self._normalize_entries(payload)
        if not entries:
            raise StreamNotFoundError("Lampac не вернул потоков")

        compatible = []
        for e in entries:
            if ctx.require_tv_compatible and is_tv_incompatible_release(
                f"{e['label']} {e['url']}", max_height=ctx.max_height
            ):
                continue
            if ctx.require_tv_compatible and int(e["height"]) > ctx.max_height:
                continue
            compatible.append(e)

        if not compatible:
            raise IncompatibleCodecError("Lampac вернул только несовместимые с ТВ потоки (HEVC/HDR/4K)")

        def _score(e: dict[str, Any]) -> tuple[int, int, int]:
            has_ru = 1 if has_russian_audio_marker(e["label"], [e["voice"]]) else 0
            pref_hit = 0
            if ctx.preferred_voiceovers:
                for idx, pv in enumerate(ctx.preferred_voiceovers):
                    if pv.casefold() in e["voice"].casefold():
                        pref_hit = len(ctx.preferred_voiceovers) - idx
                        break
            h = int(e["height"])
            capped = h if h <= ctx.max_height else max(0, ctx.max_height - (h - ctx.max_height))
            return (has_ru, pref_hit, capped)

        compatible.sort(key=_score, reverse=True)
        best = compatible[0]
        fb = next((c for c in compatible[1:] if c["url"] != best["url"] and int(c["height"]) <= int(best["height"])), None)

        best_url = str(best["url"])
        fmt = "MP4" if ".mp4" in best_url.lower().split("?")[0] else "HLS"
        studio, audio_label, audio_type = detect_audio_metadata(
            best["label"],
            voices=[best["voice"]],
            preferred=ctx.preferred_voiceovers,
            default_studio="Lampac",
        )
        headers = {"User-Agent": "BeaconMedia/1.0"}
        if isinstance(best.get("headers"), dict):
            headers.update({str(k): str(v) for k, v in best["headers"].items()})
        needs_filter = bool(
            best.get("mixed_codecs") or "mixed" in str(best["label"]).lower()
        )
        return ResolvedStreamDTO(
            upstream_url=best_url,
            fallback_upstream_url=str(fb["url"]) if fb else None,
            format=fmt,
            resolution_height=min(ctx.max_height, int(best["height"])),
            audio_label=audio_label,
            studio_name=studio,
            audio_type=audio_type,
            http_headers=headers,
            use_proxy=needs_filter,
            needs_codec_filter=needs_filter,
        )

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        url = (base_url or cfg.get("lampac_url") or "").strip().rstrip("/")
        if not url:
            return {"ok": False, "ping_ms": None, "message": "Не указан URL инстанса Lampac"}
        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        started = time.perf_counter()
        try:
            resp = await client.get(f"{url}/", timeout=5.0)
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            ok = resp.status_code < 500
            return {
                "ok": ok,
                "ping_ms": ping_ms,
                "message": (
                    f"Lampac HTTP {resp.status_code} ({ping_ms} мс)"
                    if ok
                    else f"Lampac недоступен (HTTP {resp.status_code})"
                ),
            }
        except Exception as exc:
            ping_ms = int(round((time.perf_counter() - started) * 1000))
            return {"ok": False, "ping_ms": ping_ms, "message": f"Ошибка подключения к Lampac: {exc}"}
        finally:
            if owns:
                await client.aclose()
