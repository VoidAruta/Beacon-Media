"""Online extractors provider: AniLiberty API v1 (pure httpx) + graceful anime-dl-core & HdRezkaApi adapters."""
from __future__ import annotations

import asyncio
import importlib
import logging
from typing import Any, Literal
from urllib.parse import urlparse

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
    is_tv_incompatible_release,
    make_safe_title_id,
)

logger = logging.getLogger("beacon.provider.online_extractors")

DEFAULT_ANILIBERTY_API = "https://aniliberty.top/api/v1"


def _try_import(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name)
    except ImportError:
        return None
    except Exception as exc:
        logger.warning("Optional package '%s' import failed cleanly: %s", module_name, exc)
        return None


class OnlineExtractorsProvider(BaseMediaProvider):
    """Unified extractor provider for AniLiberty API v1, anime-dl-core, and HdRezkaApi."""

    provider_key = "online_extractors"
    display_name = "Online Extractors (AniLiberty / Kodik / HDRezka)"

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        *,
        anime_dl_module: Any | None = None,
        hdrezka_module: Any | None = None,
    ) -> None:
        super().__init__(http_client=http_client)
        self._anime_dl_override = anime_dl_module
        self._hdrezka_override = hdrezka_module

    def _get_anime_dl(self) -> Any | None:
        if self._anime_dl_override is not None:
            return self._anime_dl_override
        return _try_import("anime_dl_core")

    def _get_hdrezka(self) -> Any | None:
        if self._hdrezka_override is not None:
            return self._hdrezka_override
        return _try_import("HdRezkaApi")

    def capabilities_status(self) -> dict[str, bool]:
        return {
            "aniliberty": True,
            "anime_dl_core": self._get_anime_dl() is not None,
            "hdrezka_api": self._get_hdrezka() is not None,
        }

    # ------------------------------------------------------------------
    # AniLiberty v1 (pure httpx + OP/ED intro timestamps)
    # ------------------------------------------------------------------

    def _pick_aniliberty_api_base(
        self, base_url: str | None, config: dict[str, Any]
    ) -> str:
        explicit = str(config.get("aniliberty_url") or "").strip()
        if explicit:
            return explicit.rstrip("/")
        if base_url and ("aniliberty" in base_url.lower() or "anilibria" in base_url.lower()):
            cleaned = base_url.rstrip("/")
            if not cleaned.endswith("/api/v1"):
                return f"{cleaned}/api/v1"
            return cleaned
        return DEFAULT_ANILIBERTY_API

    @staticmethod
    def _extract_release_payload(raw: Any) -> dict[str, Any] | None:
        if isinstance(raw, dict):
            if isinstance(raw.get("data"), dict):
                return raw["data"]
            if raw.get("id") or raw.get("alias") or raw.get("episodes"):
                return raw
            items = raw.get("data")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                return items[0]
        if isinstance(raw, list) and raw and isinstance(raw[0], dict):
            return raw[0]
        return None

    @staticmethod
    def _extract_timing_pair(ep: dict[str, Any]) -> tuple[int | None, int | None, int | None]:
        opening = ep.get("opening") or ep.get("skips", {}).get("opening") or {}
        ending = ep.get("ending") or ep.get("skips", {}).get("ending") or {}
        intro_start = None
        intro_end = None
        credits_start = None

        if isinstance(opening, dict):
            s = opening.get("start") if opening.get("start") is not None else opening.get("start_sec")
            e = opening.get("stop") if opening.get("stop") is not None else opening.get("end")
            if e is None:
                e = opening.get("end_sec")
            if s is not None:
                intro_start = int(s)
            if e is not None:
                intro_end = int(e)
        elif isinstance(opening, (list, tuple)) and len(opening) >= 2:
            if opening[0] is not None and opening[1] is not None:
                intro_start, intro_end = int(opening[0]), int(opening[1])

        if isinstance(ending, dict):
            cs = ending.get("start") if ending.get("start") is not None else ending.get("start_sec")
            if cs is not None:
                credits_start = int(cs)
        elif isinstance(ending, (list, tuple)) and len(ending) >= 1 and ending[0] is not None:
            credits_start = int(ending[0])

        return intro_start, intro_end, credits_start

    @staticmethod
    def _pick_aniliberty_hls(
        ep: dict[str, Any], max_height: int
    ) -> tuple[str, str | None, int]:
        candidates: list[tuple[int, str]] = []
        for h, key in ((1080, "hls_1080"), (720, "hls_720"), (480, "hls_480")):
            val = ep.get(key)
            if isinstance(val, str) and val.strip():
                candidates.append((h, val.strip()))
        # Support nested dict shapes e.g. ep["hls"]["1080"]
        hls_obj = ep.get("hls")
        if isinstance(hls_obj, dict) and not candidates:
            for h, key in ((1080, "fhd"), (1080, "1080"), (720, "hd"), (720, "720"), (480, "sd"), (480, "480")):
                val = hls_obj.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append((h, val.strip()))

        if not candidates:
            raise StreamNotFoundError("AniLiberty episode has no HLS stream URLs")

        under_cap = [c for c in candidates if c[0] <= max_height]
        chosen = max(under_cap, key=lambda x: x[0]) if under_cap else min(candidates, key=lambda x: x[0])
        fallbacks = [c for c in candidates if c[0] < chosen[0]]
        fallback_url = max(fallbacks, key=lambda x: x[0])[1] if fallbacks else None
        return chosen[1], fallback_url, chosen[0]

    async def _fetch_aniliberty_release(
        self,
        client: httpx.AsyncClient,
        api_base: str,
        *,
        alias: str | None,
        queries: list[str],
    ) -> dict[str, Any] | None:
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        if alias:
            resp = await client.get(f"{api_base}/anime/releases/{alias}", headers=headers)
            if resp.status_code == 200:
                rel = self._extract_release_payload(resp.json())
                if rel is not None:
                    return rel

        for q in queries:
            if not q or not q.strip():
                continue
            resp = await client.get(
                f"{api_base}/app/search/releases",
                params={"query": q.strip()},
                headers=headers,
            )
            if resp.status_code == 404:
                resp = await client.get(
                    f"{api_base}/anime/catalog/releases",
                    params={"f[search]": q.strip()},
                    headers=headers,
                )
            if resp.status_code in (401, 403):
                raise ProviderError(
                    f"AniLiberty HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    retryable=False,
                )
            if resp.status_code >= 400:
                continue

            raw = resp.json()
            items = raw.get("data") if isinstance(raw, dict) else raw
            if not isinstance(items, list) or not items:
                continue
            first = items[0]
            if isinstance(first, dict):
                if isinstance(first.get("episodes"), list) and first["episodes"]:
                    return first
                found_alias = first.get("alias") or first.get("id")
                if found_alias:
                    det_resp = await client.get(
                        f"{api_base}/anime/releases/{found_alias}", headers=headers
                    )
                    if det_resp.status_code == 200:
                        rel = self._extract_release_payload(det_resp.json())
                        if rel is not None:
                            return rel
                    return first
        return None

    async def _resolve_aniliberty(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        api_base: str,
    ) -> ResolvedStreamDTO:
        alias = ctx.external_ids.aniliberty_alias if ctx.external_ids else None
        queries = [q for q in (ctx.title, ctx.romaji_title, ctx.original_title) if q]
        release = await self._fetch_aniliberty_release(
            client, api_base, alias=alias, queries=queries
        )
        if release is None:
            raise StreamNotFoundError("Релиз не найден на AniLiberty")

        episodes = release.get("episodes") or []
        if not isinstance(episodes, list) or not episodes:
            raise StreamNotFoundError("У релиза AniLiberty отсутствуют серии")

        target_ep: dict[str, Any] | None = None
        wanted_ord = 1 if ctx.content_type == "MOVIE" or ctx.episode_number <= 0 else ctx.episode_number
        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            ordinal = ep.get("ordinal") if ep.get("ordinal") is not None else ep.get("number")
            if ordinal is not None and int(float(ordinal)) == wanted_ord:
                target_ep = ep
                break
        if target_ep is None and len(episodes) >= wanted_ord:
            target_ep = episodes[wanted_ord - 1]
        if target_ep is None:
            target_ep = episodes[0]

        upstream, fallback, height = self._pick_aniliberty_hls(target_ep, ctx.max_height)
        intro_start, intro_end, credits_start = self._extract_timing_pair(target_ep)
        discovered_alias = release.get("alias") or release.get("id")
        ext_updates: dict[str, Any] = {}
        if discovered_alias and not alias:
            ext_updates["aniliberty_alias"] = str(discovered_alias)

        return ResolvedStreamDTO(
            upstream_url=upstream,
            fallback_upstream_url=fallback,
            format="HLS",
            resolution_height=height,
            audio_label="AniLiberty (RUS)",
            studio_name="AniLiberty",
            audio_type="DUB",
            http_headers={"User-Agent": "BeaconMedia/1.0"},
            use_proxy=False,
            intro_start_sec=intro_start,
            intro_end_sec=intro_end,
            credits_start_sec=credits_start,
            external_id_updates=ext_updates,
        )

    # ------------------------------------------------------------------
    # Optional anime-dl-core adapter (Kodik / Alloha / VK Video)
    # ------------------------------------------------------------------

    async def _resolve_with_anime_dl_core(
        self, ctx: PlaybackContextDTO
    ) -> ResolvedStreamDTO:
        mod = self._get_anime_dl()
        if mod is None:
            raise StreamNotFoundError("anime-dl-core не установлен")

        # Support either async/sync `extract` / `resolve` / `search` helper exposed by anime-dl-core
        extract_fn = getattr(mod, "resolve_stream", None) or getattr(mod, "extract", None)
        if extract_fn is None:
            raise StreamNotFoundError("anime-dl-core не предоставляет совместимый API извлечения")

        res = extract_fn(
            title=ctx.title,
            original_title=ctx.original_title or ctx.romaji_title,
            season=ctx.season_number,
            episode=ctx.episode_number,
            shikimori_id=ctx.external_ids.shikimori_id if ctx.external_ids else None,
            preferred_voiceovers=ctx.preferred_voiceovers,
            max_height=ctx.max_height,
        )
        if asyncio.iscoroutine(res):
            res = await res

        if not isinstance(res, dict) or not res.get("url"):
            raise StreamNotFoundError("anime-dl-core не вернул поток")

        url = str(res["url"])
        if ctx.require_tv_compatible and is_tv_incompatible_release(
            f"{url} {res.get('codec', '')}", max_height=ctx.max_height
        ):
            raise IncompatibleCodecError("anime-dl-core stream incompatible with MS_OMX")

        fmt = "MP4" if url.lower().split("?")[0].endswith(".mp4") else "HLS"
        studio = str(res.get("studio") or res.get("translator") or "Kodik")
        needs_filter = bool(res.get("mixed_codecs"))
        return ResolvedStreamDTO(
            upstream_url=url,
            fallback_upstream_url=res.get("fallback_url"),
            format=fmt,
            resolution_height=min(ctx.max_height, int(res.get("height") or 720)),
            audio_label=studio,
            studio_name=studio,
            audio_type="SUB" if str(res.get("audio_type", "")).upper() == "SUB" else "DUB",
            http_headers={str(k): str(v) for k, v in (res.get("headers") or {}).items()},
            use_proxy=needs_filter,
            needs_codec_filter=needs_filter,
        )

    # ------------------------------------------------------------------
    # Optional HdRezkaApi adapter with configurable mirror URL
    # ------------------------------------------------------------------

    async def _resolve_with_hdrezka(
        self, ctx: PlaybackContextDTO, mirror_url: str | None
    ) -> ResolvedStreamDTO:
        mod = self._get_hdrezka()
        if mod is None:
            raise StreamNotFoundError("HdRezkaApi не установлен")

        rezka_cls = getattr(mod, "HdRezka", None) or getattr(mod, "HdRezkaApi", None)
        if rezka_cls is None:
            raise StreamNotFoundError("HdRezkaApi класс не найден")

        target_url = ctx.external_ids.rezka_url if ctx.external_ids else None
        if not target_url:
            if not mirror_url:
                raise StreamNotFoundError("Зеркало HDRezka и rezka_url не заданы")
            search_cls = getattr(mod, "HdRezkaSearch", None)
            if search_cls is None:
                raise StreamNotFoundError("HdRezkaSearch не найден в HdRezkaApi")

            def _search_sync() -> str | None:
                searcher = search_cls(mirror_url.rstrip("/"))
                found = searcher(ctx.title)
                if isinstance(found, list) and found:
                    first = found[0]
                    return str(getattr(first, "url", None) or first.get("url") if isinstance(first, dict) else first)
                return None

            target_url = await asyncio.to_thread(_search_sync)
            if not target_url:
                raise StreamNotFoundError("Тайтл не найден на зеркале HDRezka")

        def _extract_sync() -> dict[str, Any]:
            api_obj = rezka_cls(target_url)
            translators = getattr(api_obj, "translators", {}) or {}
            chosen_tr = None
            if translators and ctx.preferred_voiceovers:
                for pref in ctx.preferred_voiceovers:
                    for tr_name in translators:
                        if pref.casefold() in str(tr_name).casefold():
                            chosen_tr = str(tr_name)
                            break
                    if chosen_tr:
                        break
            if chosen_tr is None and translators:
                chosen_tr = str(next(iter(translators.keys())))

            if ctx.content_type == "MOVIE":
                stream = api_obj.getStream(translation=chosen_tr) if chosen_tr else api_obj.getStream()
            else:
                stream = (
                    api_obj.getStream(ctx.season_number or 1, ctx.episode_number or 1, translation=chosen_tr)
                    if chosen_tr
                    else api_obj.getStream(ctx.season_number or 1, ctx.episode_number or 1)
                )

            videos = getattr(stream, "videos", {}) or {}
            best_h = 480
            best_url = ""
            fallback_url = None
            for q_label, q_urls in videos.items():
                digits = "".join(ch for ch in str(q_label) if ch.isdigit())
                h = int(digits) if digits else 720
                if h > ctx.max_height:
                    continue
                candidate = q_urls[0] if isinstance(q_urls, (list, tuple)) else str(q_urls)
                if h >= best_h:
                    if best_url and h > best_h:
                        fallback_url = best_url
                    best_h = h
                    best_url = str(candidate)
            return {
                "url": best_url,
                "fallback_url": fallback_url,
                "height": best_h,
                "studio": chosen_tr or "HDRezka",
                "target_url": target_url,
            }

        res = await asyncio.to_thread(_extract_sync)
        if not res.get("url"):
            raise StreamNotFoundError("HDRezka не вернула совместимый поток")

        url = str(res["url"])
        fmt = "MP4" if ".mp4" in url.lower().split("?")[0] else "HLS"
        studio, audio_label, audio_type = detect_audio_metadata(
            str(res["studio"]),
            voices=[str(res["studio"])],
            preferred=ctx.preferred_voiceovers,
            default_studio="HDRezka",
        )
        return ResolvedStreamDTO(
            upstream_url=url,
            fallback_upstream_url=res.get("fallback_url"),
            format=fmt,
            resolution_height=int(res["height"]),
            audio_label=audio_label,
            studio_name=studio,
            audio_type=audio_type,
            http_headers={
                "Referer": mirror_url or "https://hdrezka.ag/",
                "User-Agent": "BeaconMedia/1.0",
            },
            use_proxy=False,
            external_id_updates={"rezka_url": str(res["target_url"])},
        )

    # ------------------------------------------------------------------
    # BaseMediaProvider catalog, search & episode helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _abs_al_url(raw_path: str | None, api_base: str) -> str | None:
        if not raw_path or not str(raw_path).strip():
            return None
        val = str(raw_path).strip()
        if val.startswith(("http://", "https://")):
            return val
        parsed = urlparse(api_base)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else "https://aniliberty.top"
        return f"{origin}{val if val.startswith('/') else '/' + val}"

    @staticmethod
    def _extract_al_poster(rel: dict[str, Any], api_base: str) -> str | None:
        poster = rel.get("poster")
        if isinstance(poster, str):
            return OnlineExtractorsProvider._abs_al_url(poster, api_base)
        if isinstance(poster, dict):
            opt = poster.get("optimized") if isinstance(poster.get("optimized"), dict) else {}
            raw = (
                poster.get("preview")
                or poster.get("src")
                or opt.get("preview")
                or opt.get("src")
                or poster.get("thumbnail")
                or poster.get("url")
            )
            return OnlineExtractorsProvider._abs_al_url(raw, api_base)
        return None

    def _episodes_from_al_release(
        self, rel: dict[str, Any], *, alias: str, title_id: str, duration_min: int, is_movie: bool
    ) -> list[EpisodeDTO]:
        raw_eps = rel.get("episodes") or []
        if not isinstance(raw_eps, list):
            raw_eps = []

        eps: list[EpisodeDTO] = []
        seen_pairs: set[tuple[int, int]] = set()
        for idx, ep in enumerate(raw_eps, start=1):
            if not isinstance(ep, dict):
                continue
            raw_ord = ep.get("ordinal") if ep.get("ordinal") is not None else ep.get("number")
            try:
                ord_num = max(1, int(round(float(raw_ord))) if raw_ord is not None else idx)
            except (TypeError, ValueError):
                ord_num = idx
            s_num = 0 if is_movie else 1
            e_num = 0 if is_movie else ord_num
            if (s_num, e_num) in seen_pairs:
                continue
            seen_pairs.add((s_num, e_num))

            intro_s, intro_e, cred_s = self._extract_timing_pair(ep)
            ep_dur = int(ep.get("duration") or max(1, duration_min) * 60)
            ep_id = (
                f"ep_{title_id}_movie"
                if is_movie
                else f"ep_{title_id}_s01_e{ord_num:02d}"
            )
            eps.append(
                EpisodeDTO(
                    episode_id=ep_id,
                    season_number=s_num,
                    episode_number=e_num,
                    title=str(ep.get("name") or (rel.get("name", {}).get("main") if isinstance(rel.get("name"), dict) else None) or f"Серия {ord_num}"),
                    subtitle=ep.get("name_english"),
                    duration_sec=ep_dur,
                    intro_start_sec=intro_s,
                    intro_end_sec=intro_e,
                    credits_start_sec=cred_s,
                    external_episode_id=f"al:{alias}:{ord_num}",
                    available_audio=[AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru")],
                )
            )
            if is_movie:
                break

        if not eps:
            # Fallback playable stub if release metadata exists without embedded episode list
            latest = rel.get("latest_episode")
            if is_movie:
                eps.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_movie",
                        season_number=0,
                        episode_number=0,
                        title="Фильм",
                        subtitle=None,
                        duration_sec=max(1, duration_min) * 60,
                        external_episode_id=f"al:{alias}:1",
                        available_audio=[AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru")],
                    )
                )
            elif isinstance(latest, dict) and latest.get("ordinal") is not None:
                ord_num = max(1, int(float(latest["ordinal"])))
                intro_s, intro_e, cred_s = self._extract_timing_pair(latest)
                eps.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s01_e{ord_num:02d}",
                        season_number=1,
                        episode_number=ord_num,
                        title=str(latest.get("name") or f"Серия {ord_num}"),
                        subtitle=None,
                        duration_sec=int(latest.get("duration") or max(1, duration_min) * 60),
                        intro_start_sec=intro_s,
                        intro_end_sec=intro_e,
                        credits_start_sec=cred_s,
                        external_episode_id=f"al:{alias}:{ord_num}",
                        available_audio=[AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru")],
                    )
                )
            elif int(rel.get("episodes_total") or 0) > 0:
                eps.append(
                    EpisodeDTO(
                        episode_id=f"ep_{title_id}_s01_e01",
                        season_number=1,
                        episode_number=1,
                        title="Серия 1",
                        subtitle=None,
                        duration_sec=max(1, duration_min) * 60,
                        external_episode_id=f"al:{alias}:1",
                        available_audio=[AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru")],
                    )
                )
        return eps

    def _dto_from_aniliberty_release(
        self, rel: dict[str, Any], api_base: str
    ) -> MediaTitleDTO | None:
        alias = str(rel.get("alias") or rel.get("code") or rel.get("id") or "").strip()
        if not alias:
            return None

        name_raw = rel.get("name") or rel.get("names")
        title_ru = ""
        orig_title: str | None = None
        if isinstance(name_raw, dict):
            title_ru = str(name_raw.get("main") or name_raw.get("ru") or "").strip()
            orig_title = (
                name_raw.get("english") or name_raw.get("en") or name_raw.get("alternative")
            )
            if not title_ru and orig_title:
                title_ru = str(orig_title).strip()
        elif isinstance(name_raw, str):
            title_ru = name_raw.strip()
            orig_title = rel.get("name_english")
        if not title_ru:
            title_ru = alias

        type_raw = rel.get("type")
        type_val = (
            str(type_raw.get("value") or "")
            if isinstance(type_raw, dict)
            else str(type_raw or "TV")
        ).upper()
        is_movie = type_val == "MOVIE"

        year = int(rel.get("year") or 2024)
        duration_min = int(rel.get("average_duration_of_episode") or (90 if is_movie else 24))
        rating_raw = rel.get("rating")
        rating_val = 7.8
        if isinstance(rating_raw, dict) and rating_raw.get("average"):
            try:
                rating_val = float(rating_raw["average"])
            except (TypeError, ValueError):
                rating_val = 7.8
        elif isinstance(rating_raw, (int, float)) and rating_raw > 0:
            rating_val = float(rating_raw)
        if rating_val <= 0:
            rating_val = 7.8

        genres_list = []
        for g in rel.get("genres") or []:
            if isinstance(g, dict) and g.get("name"):
                genres_list.append(str(g["name"]))
            elif isinstance(g, str) and g.strip():
                genres_list.append(g.strip())
        genres_label = " • ".join(genres_list[:3]) or "Аниме"
        genre_low = genres_label.casefold()

        is_ongoing = bool(rel.get("is_ongoing"))
        series_status: Literal["RELEASED", "ONGOING", "COMPLETED", "ANNOUNCED"] = (
            "RELEASED" if is_movie else ("ONGOING" if is_ongoing else "COMPLETED")
        )
        pub = rel.get("publish_day")
        air_dow: int | None = None
        if isinstance(pub, dict) and pub.get("value") is not None:
            try:
                val = int(pub["value"])
                if 1 <= val <= 7:
                    air_dow = val
            except (TypeError, ValueError):
                pass
        elif isinstance(pub, int) and 1 <= pub <= 7:
            air_dow = pub

        poster_url = self._extract_al_poster(rel, api_base)
        desc = str(rel.get("description") or "").strip()
        tagline = (desc[:110] + "...") if len(desc) > 110 else (desc or genres_label)
        title_id = make_safe_title_id("ttl_al_", alias)

        tags: list[tuple[str, str]] = [("ORIGIN", "ASIAN"), ("ERA", "MODERN")]
        if "комед" in genre_low:
            tags.append(("TOPIC", "LIGHT_COMEDY"))
        elif "детектив" in genre_low:
            tags.append(("TOPIC", "DETECTIVE_MYSTERY"))
        else:
            tags.append(("TOPIC", "FAMILY_STORIES"))
        if "ужас" in genre_low:
            tags.append(("STOP_FLAG", "HORROR_MYSTIC"))

        ext_ids: dict[str, Any] = {"aniliberty_alias": alias}
        shiki_raw = rel.get("shikimori")
        if isinstance(shiki_raw, dict) and shiki_raw.get("id"):
            ext_ids["shikimori_id"] = str(shiki_raw["id"])
        elif isinstance(shiki_raw, int) or (isinstance(shiki_raw, str) and shiki_raw.isdigit()):
            ext_ids["shikimori_id"] = str(shiki_raw)

        episodes = self._episodes_from_al_release(
            rel, alias=alias, title_id=title_id, duration_min=duration_min, is_movie=is_movie
        )
        return MediaTitleDTO(
            title_id=title_id,
            external_id=f"al:{alias}",
            type="MOVIE" if is_movie else "SERIES",
            content_kind="ANIME",
            title=title_ru,
            original_title=str(orig_title) if orig_title else None,
            romaji_title=str(orig_title) if orig_title else None,
            year=year,
            duration_minutes=duration_min,
            seasons_count=0 if is_movie else 1,
            country_label="Япония",
            genres_label=genres_label,
            rating=round(rating_val, 1),
            short_tagline=tagline,
            short_description=desc or f"{title_ru} ({year})",
            series_status=series_status,
            air_day_of_week=air_dow,
            poster_source_url=poster_url,
            backdrop_source_url=poster_url,
            palette_rgb=(48, 56, 98),
            tags=list(dict.fromkeys(tags)),
            episodes=episodes,
            external_ids=ext_ids,
        )

    async def _enrich_al_releases(
        self, client: httpx.AsyncClient, api_base: str, raw_items: list[dict[str, Any]], limit: int
    ) -> list[MediaTitleDTO]:
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        dtos: list[MediaTitleDTO] = []
        for item in raw_items[:limit]:
            if not isinstance(item, dict):
                continue
            rel = item
            alias = str(item.get("alias") or item.get("code") or item.get("id") or "").strip()
            if not alias:
                continue
            if not item.get("episodes"):
                try:
                    det_resp = await client.get(
                        f"{api_base}/anime/releases/{alias}", headers=headers, timeout=4.0
                    )
                    if det_resp.status_code == 200:
                        extracted = self._extract_release_payload(det_resp.json())
                        if extracted is not None:
                            rel = extracted
                except Exception:
                    pass
            dto = self._dto_from_aniliberty_release(rel, api_base)
            if dto is not None:
                dtos.append(dto)
        return dtos

    async def _fetch_aniliberty_latest(
        self, client: httpx.AsyncClient, api_base: str, limit: int, *, page: int = 1
    ) -> list[MediaTitleDTO]:
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        if page > 1:
            resp = await client.get(
                f"{api_base}/anime/catalog/releases",
                params={"limit": limit, "page": page},
                headers=headers,
                timeout=6.0,
            )
        else:
            resp = await client.get(
                f"{api_base}/anime/releases/latest",
                params={"limit": limit},
                headers=headers,
                timeout=6.0,
            )
        if resp.status_code >= 400:
            return []
        raw = resp.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        return await self._enrich_al_releases(client, api_base, items, limit)

    async def _search_aniliberty_catalog(
        self, client: httpx.AsyncClient, api_base: str, query: str, limit: int
    ) -> list[MediaTitleDTO]:
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        resp = await client.get(
            f"{api_base}/anime/catalog/releases",
            params={"f[search]": query.strip(), "limit": limit},
            headers=headers,
            timeout=5.0,
        )
        if resp.status_code == 404:
            resp = await client.get(
                f"{api_base}/app/search/releases",
                params={"query": query.strip()},
                headers=headers,
                timeout=5.0,
            )
        if resp.status_code >= 400:
            return []
        raw = resp.json()
        items = raw.get("data") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        return await self._enrich_al_releases(client, api_base, items, limit)

    @staticmethod
    def _adapter_item_to_dto(
        item: Any,
        *,
        default_kind: str,
        prefix: str,
        mirror_url: str | None = None,
    ) -> MediaTitleDTO | None:
        if isinstance(item, dict):
            title = str(item.get("title") or item.get("name") or "").strip()
            ext_url = str(item.get("url") or item.get("link") or item.get("rezka_url") or "").strip()
            raw_id = str(item.get("id") or item.get("external_id") or ext_url or title).strip()
            year = int(item.get("year") or 2024) if str(item.get("year") or "").isdigit() else 2024
            kind_raw = str(item.get("content_kind") or item.get("type") or default_kind).upper()
            poster = item.get("poster") or item.get("poster_url") or item.get("cover")
            desc = str(item.get("description") or "").strip()
            genres_label = str(item.get("genres") or item.get("genres_label") or kind_raw)
            kp_id = int(item["kp_id"]) if item.get("kp_id") is not None else None
            imdb_id = str(item["imdb_id"]) if item.get("imdb_id") else None
            shiki_id = str(item["shikimori_id"]) if item.get("shikimori_id") else None
            rating = float(item.get("rating") or 7.5)
        else:
            title = str(getattr(item, "title", None) or getattr(item, "name", None) or "").strip()
            ext_url = str(getattr(item, "url", None) or "").strip()
            raw_id = ext_url or title
            year_raw = getattr(item, "year", 2024)
            year = int(year_raw) if str(year_raw or "").isdigit() else 2024
            kind_raw = str(getattr(item, "type", None) or default_kind).upper()
            poster = getattr(item, "poster", None) or getattr(item, "image", None)
            desc = str(getattr(item, "description", "") or "")
            genres_label = str(getattr(item, "genre", None) or default_kind)
            kp_id = None
            imdb_id = None
            shiki_id = None
            rating = 7.5

        if not title:
            return None
        if kind_raw in ("MOVIE", "FILM", "ФИЛЬМ"):
            mapped_kind: Literal["MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA"] = "MOVIE"
        elif kind_raw in ("ANIME", "АНИМЕ"):
            mapped_kind = "ANIME"
        elif kind_raw in ("DONGHUA", "ДОНХУА"):
            mapped_kind = "DONGHUA"
        elif kind_raw in ("DORAMA", "ДОРАМА", "DRAMA"):
            mapped_kind = "DORAMA"
        else:
            mapped_kind = "SERIES"

        is_movie = mapped_kind == "MOVIE"
        title_id = make_safe_title_id(prefix, raw_id)
        if ext_url and mirror_url and ext_url.startswith("/"):
            ext_url = f"{mirror_url.rstrip('/')}{ext_url}"

        ext_ids: dict[str, Any] = {}
        if ext_url:
            ext_ids["rezka_url"] = ext_url
        if kp_id is not None:
            ext_ids["kp_id"] = kp_id
        if imdb_id:
            ext_ids["imdb_id"] = imdb_id
        if shiki_id:
            ext_ids["shikimori_id"] = shiki_id

        ep = (
            EpisodeDTO(
                episode_id=f"ep_{title_id}_movie",
                season_number=0,
                episode_number=0,
                title=title,
                subtitle=None,
                duration_sec=6000,
                external_episode_id=f"{prefix}:{raw_id}:0:0",
                available_audio=[AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")],
            )
            if is_movie
            else EpisodeDTO(
                episode_id=f"ep_{title_id}_s01_e01",
                season_number=1,
                episode_number=1,
                title="Серия 1",
                subtitle=None,
                duration_sec=2400,
                external_episode_id=f"{prefix}:{raw_id}:1:1",
                available_audio=[AudioTrackDTO("Русская озвучка", "Русская озвучка", "DUB", "ru")],
            )
        )
        return MediaTitleDTO(
            title_id=title_id,
            external_id=f"{prefix}{raw_id}",
            type="MOVIE" if is_movie else "SERIES",
            content_kind=mapped_kind,
            title=title,
            year=year,
            duration_minutes=100 if is_movie else 40,
            seasons_count=0 if is_movie else 1,
            country_label="Мир",
            genres_label=genres_label,
            rating=round(rating, 1),
            short_tagline=genres_label,
            short_description=desc or f"{title} ({year})",
            poster_source_url=str(poster) if poster else None,
            backdrop_source_url=str(poster) if poster else None,
            tags=[("TOPIC", "FAMILY_STORIES"), ("ERA", "MODERN" if year >= 2005 else "CLASSIC")],
            episodes=[ep],
            external_ids=ext_ids,
        )

    async def _catalog_via_optional_adapters(
        self,
        *,
        query: str | None,
        content_kind: str | None,
        limit: int,
        base_url: str | None,
        config: dict[str, Any],
    ) -> list[MediaTitleDTO]:
        out: list[MediaTitleDTO] = []
        default_kind = (
            content_kind
            if content_kind in ("MOVIE", "SERIES", "ANIME", "DONGHUA", "DORAMA")
            else "MOVIE"
        )
        enable_adl = bool(config.get("enable_anime_dl_core", True))
        enable_rezka = bool(config.get("enable_rezka", True))

        adl = self._get_anime_dl() if enable_adl else None
        if adl is not None:
            try:
                fn = (
                    (getattr(adl, "search_catalog", None) or getattr(adl, "search", None))
                    if query
                    else (getattr(adl, "fetch_catalog", None) or getattr(adl, "latest", None))
                )
                if fn is not None:
                    res = (
                        fn(query=query, content_kind=content_kind, limit=limit, base_url=base_url)
                        if query
                        else fn(content_kind=content_kind, limit=limit, base_url=base_url)
                    )
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, list):
                        for item in res[:limit]:
                            dto = self._adapter_item_to_dto(
                                item, default_kind=default_kind, prefix="ttl_adl_"
                            )
                            if dto is not None:
                                out.append(dto)
            except Exception as exc:
                logger.warning("anime_dl_core catalog/search adapter failed: %s", exc)

        rezka_mirror = str(
            config.get("rezka_mirror")
            or (
                base_url
                if base_url and "anilib" not in base_url.lower()
                else ""
            )
        ).strip() or None
        rezka_mod = self._get_hdrezka() if (enable_rezka and rezka_mirror) else None
        if rezka_mod is not None and rezka_mirror:
            try:
                if query:
                    search_cls = getattr(rezka_mod, "HdRezkaSearch", None)
                    if search_cls is not None:
                        def _run_rezka_search() -> list[Any]:
                            return list(search_cls(rezka_mirror.rstrip("/"))(query) or [])

                        found = await asyncio.to_thread(_run_rezka_search)
                        for item in found[:limit]:
                            dto = self._adapter_item_to_dto(
                                item,
                                default_kind=default_kind,
                                prefix="ttl_rezka_",
                                mirror_url=rezka_mirror,
                            )
                            if dto is not None:
                                out.append(dto)
                else:
                    cat_fn = getattr(rezka_mod, "fetch_catalog", None) or getattr(
                        rezka_mod, "get_latest", None
                    )
                    if cat_fn is not None:
                        found = await asyncio.to_thread(
                            cat_fn, rezka_mirror.rstrip("/"), content_kind, limit
                        )
                        for item in (found or [])[:limit]:
                            dto = self._adapter_item_to_dto(
                                item,
                                default_kind=default_kind,
                                prefix="ttl_rezka_",
                                mirror_url=rezka_mirror,
                            )
                            if dto is not None:
                                out.append(dto)
            except Exception as exc:
                logger.warning("HdRezkaApi catalog/search adapter failed: %s", exc)

        return out[:limit]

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
        capped = clamp_catalog_limit(limit)
        req_page = max(1, page)
        kind_up = (content_kind or "ALL").strip().upper()
        enable_al = bool(cfg.get("enable_aniliberty", True))
        api_base = self._pick_aniliberty_api_base(base_url, cfg)

        results: list[MediaTitleDTO] = []
        if enable_al and kind_up in ("ALL", "ANIME"):
            client = self._require_http_client()
            owns = self.http_client is None
            try:
                results.extend(
                    await self._fetch_aniliberty_latest(
                        client, api_base, capped, page=req_page
                    )
                )
            except Exception as exc:
                logger.warning("AniLiberty fetch_catalog failed: %s", exc)
            finally:
                if owns:
                    await client.aclose()

        if len(results) < capped and req_page == 1:
            adapter_items = await self._catalog_via_optional_adapters(
                query=None,
                content_kind=kind_up if kind_up != "ALL" else None,
                limit=capped - len(results),
                base_url=base_url,
                config=cfg,
            )
            results.extend(adapter_items)
        return results[:capped]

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
        capped = clamp_catalog_limit(limit)
        kind_up = (content_kind or "ALL").strip().upper()
        enable_al = bool(cfg.get("enable_aniliberty", True))
        api_base = self._pick_aniliberty_api_base(base_url, cfg)

        results: list[MediaTitleDTO] = []
        if enable_al and kind_up in ("ALL", "ANIME"):
            client = self._require_http_client()
            owns = self.http_client is None
            try:
                results.extend(
                    await self._search_aniliberty_catalog(client, api_base, query, capped)
                )
            except Exception as exc:
                logger.warning("AniLiberty search_catalog failed: %s", exc)
            finally:
                if owns:
                    await client.aclose()

        if len(results) < capped:
            adapter_items = await self._catalog_via_optional_adapters(
                query=query,
                content_kind=kind_up if kind_up != "ALL" else None,
                limit=capped - len(results),
                base_url=base_url,
                config=cfg,
            )
            results.extend(adapter_items)
        return results[:capped]

    async def fetch_collections(self) -> list[MediaTitleDTO]:
        return await self.fetch_catalog(content_kind="ANIME", limit=MAX_CATALOG_BATCH_LIMIT)

    async def search(self, query: str) -> list[MediaTitleDTO]:
        return await self.search_catalog(query, limit=MAX_CATALOG_BATCH_LIMIT)

    async def get_title_details(self, external_id: str) -> MediaTitleDTO | None:
        return None

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        if not external_id.startswith("al:"):
            return []
        alias = external_id[3:]
        client = self._require_http_client()
        owns = self.http_client is None
        try:
            rel = await self._fetch_aniliberty_release(
                client, DEFAULT_ANILIBERTY_API, alias=alias, queries=[]
            )
        finally:
            if owns:
                await client.aclose()

        if rel is None:
            return []
        eps: list[EpisodeDTO] = []
        for idx, ep in enumerate(rel.get("episodes") or [], start=1):
            if not isinstance(ep, dict):
                continue
            ord_num = int(float(ep.get("ordinal") or ep.get("number") or idx))
            intro_s, intro_e, cred_s = self._extract_timing_pair(ep)
            eps.append(
                EpisodeDTO(
                    episode_id=f"ep_al_{alias}_s01_e{ord_num:02d}",
                    season_number=1,
                    episode_number=ord_num,
                    title=str(ep.get("name") or f"Серия {ord_num}"),
                    subtitle=ep.get("name_english"),
                    duration_sec=int(ep.get("duration") or 1440),
                    intro_start_sec=intro_s,
                    intro_end_sec=intro_e,
                    credits_start_sec=cred_s,
                    external_episode_id=f"al:{alias}:{ord_num}",
                    available_audio=[AudioTrackDTO("AniLiberty", "AniLiberty (RUS)", "DUB", "ru")],
                )
            )
        return eps

    async def resolve_stream(
        self,
        external_episode_id: str,
        max_height: int = 1080,
        preferred_voiceovers: list[str] | None = None,
    ) -> ResolvedStreamDTO:
        # Support direct al:<alias>:<episode_ordinal> for proxy re-resolve
        if external_episode_id.startswith("al:"):
            parts = external_episode_id.split(":")
            alias = parts[1] if len(parts) >= 2 else ""
            ep_num = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
            ctx = PlaybackContextDTO(
                title_id="",
                episode_id="",
                title=alias,
                content_type="SERIES",
                content_kind="ANIME",
                season_number=1,
                episode_number=ep_num,
                external_episode_id=external_episode_id,
                max_height=max_height,
                preferred_voiceovers=preferred_voiceovers or [],
            )
            client = self._require_http_client()
            owns = self.http_client is None
            try:
                return await self._resolve_aniliberty(client, ctx, DEFAULT_ANILIBERTY_API)
            finally:
                if owns:
                    await client.aclose()
        raise StreamNotFoundError("OnlineExtractorsProvider requires PlaybackContextDTO")

    async def resolve_for_title(self, ctx: PlaybackContextDTO) -> ResolvedStreamDTO:
        cfg = ctx.source_config or {}
        enable_al = bool(cfg.get("enable_aniliberty", True))
        enable_adl = bool(cfg.get("enable_anime_dl_core", True))
        enable_rezka = bool(cfg.get("enable_rezka", True))
        api_base = self._pick_aniliberty_api_base(ctx.source_base_url, cfg)
        rezka_mirror = str(
            cfg.get("rezka_mirror")
            or (
                ctx.source_base_url
                if ctx.source_base_url and "anilib" not in ctx.source_base_url.lower()
                else ""
            )
        ).strip() or None

        is_anime = (
            ctx.content_kind in ("ANIME", "DONGHUA")
            or bool(ctx.external_ids and (ctx.external_ids.aniliberty_alias or ctx.external_ids.shikimori_id))
        )

        last_err: Exception | None = None
        client = self._require_http_client()
        owns = self.http_client is None
        try:
            if enable_al and is_anime:
                try:
                    return await self._resolve_aniliberty(client, ctx, api_base)
                except ProviderError as exc:
                    if exc.status_code in (401, 403):
                        raise
                    last_err = exc

            if enable_adl and (is_anime or self._get_anime_dl() is not None):
                try:
                    return await self._resolve_with_anime_dl_core(ctx)
                except Exception as exc:
                    last_err = exc

            if enable_rezka and (rezka_mirror or (ctx.external_ids and ctx.external_ids.rezka_url)):
                try:
                    return await self._resolve_with_hdrezka(ctx, rezka_mirror)
                except Exception as exc:
                    last_err = exc
        finally:
            if owns:
                await client.aclose()

        if isinstance(last_err, ProviderError):
            raise last_err
        raise StreamNotFoundError(str(last_err) if last_err else "Онлайн-экстракторы не нашли поток")

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        caps = self.capabilities_status()
        api_base = self._pick_aniliberty_api_base(base_url, cfg)
        client = self._require_http_client()
        owns = self.http_client is None
        al_ok = False
        al_status = "err"
        try:
            resp = await client.get(
                f"{api_base}/app/search/releases",
                params={"query": "frieren"},
                headers={"User-Agent": "BeaconMedia/1.0"},
                timeout=5.0,
            )
            al_ok = resp.status_code < 400
            al_status = f"HTTP {resp.status_code}"
        except Exception as exc:
            al_status = str(exc)
        finally:
            if owns:
                await client.aclose()

        return {
            "ok": al_ok,
            "capabilities": caps,
            "message": (
                f"AniLiberty: {al_status} | anime-dl-core: {'да' if caps['anime_dl_core'] else 'не уст.'} | "
                f"HdRezkaApi: {'да' if caps['hdrezka_api'] else 'не уст.'}"
            ),
        }
