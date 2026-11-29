"""Online extractors provider: AniLiberty API v1 (pure httpx) + graceful anime-dl-core & HdRezkaApi adapters."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import re
import time
from typing import Any, Callable, Literal
from urllib.parse import urljoin, urlparse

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
    is_original_japanese_audio_label,
    is_tv_incompatible_release,
    make_safe_title_id,
)
from app.providers.audio_parser import parse_audio_and_codecs, quality_label_for_height
from app.providers.matching import (
    MIN_AUTO_MATCH_SCORE,
    MIN_PERSIST_CONFIDENCE,
    MatchCandidate,
    extract_year_from_text,
    normalize_match_text,
    normalize_release_type,
    score_release_candidate,
)
from app.services.stream_models import StreamVariantDTO, make_variant_id

logger = logging.getLogger("beacon.provider.online_extractors")

DEFAULT_ANILIBERTY_API = "https://aniliberty.top/api/v1"
FAILOVER_HTTP_STATUSES = {403, 502, 503, 504, 520, 521, 522, 523, 524}
SYNC_EXTRACTOR_TIMEOUT_SEC = 8.0

_IMDB_ID_RE = re.compile(r"\b(tt\d{6,9})\b", re.IGNORECASE)
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")
_NON_ALNUM_RE = re.compile(r"[^a-zа-я0-9]+", re.IGNORECASE)


async def _call_nonblocking_bounded(
    fn: Callable[..., Any],
    *args: Any,
    timeout_sec: float = SYNC_EXTRACTOR_TIMEOUT_SEC,
    **kwargs: Any,
) -> Any:
    """Execute sync callables in a worker thread and await async callables with a strict timeout."""
    if inspect.iscoroutinefunction(fn):
        return await asyncio.wait_for(fn(*args, **kwargs), timeout=timeout_sec)
    res = await asyncio.wait_for(
        asyncio.to_thread(fn, *args, **kwargs),
        timeout=timeout_sec,
    )
    if inspect.isawaitable(res):
        return await asyncio.wait_for(res, timeout=timeout_sec)
    return res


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
        aniliberty_base: str | None = None,
        anime_dl_module: Any | None = None,
        hdrezka_module: Any | None = None,
    ) -> None:
        super().__init__(http_client=http_client)
        self.aniliberty_base = aniliberty_base.strip().rstrip("/") if aniliberty_base else None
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

    @staticmethod
    def _parse_mirror_urls(raw: Any) -> list[str]:
        if not raw:
            return []
        items: list[str] = []
        if isinstance(raw, (list, tuple)):
            for x in raw:
                if isinstance(x, str) and x.strip():
                    items.append(x.strip().rstrip("/"))
        elif isinstance(raw, str):
            for part in re.split(r"[\n,;]+", raw):
                cleaned = part.strip().rstrip("/")
                if cleaned:
                    items.append(cleaned)
        deduped: list[str] = []
        seen: set[str] = set()
        for u in items:
            if u.startswith(("http://", "https://")) and u not in seen:
                seen.add(u)
                deduped.append(u)
        return deduped

    def _pick_aniliberty_api_base(
        self, base_url: str | None, config: dict[str, Any]
    ) -> str:
        explicit = str(config.get("aniliberty_url") or "").strip()
        if explicit:
            cleaned = explicit.rstrip("/")
            if not cleaned.endswith("/api/v1") and "/api/" not in cleaned:
                return f"{cleaned}/api/v1"
            return cleaned
        if base_url and ("aniliberty" in base_url.lower() or "anilibria" in base_url.lower()):
            cleaned = base_url.rstrip("/")
            if not cleaned.endswith("/api/v1"):
                return f"{cleaned}/api/v1"
            return cleaned
        if self.aniliberty_base:
            return self.aniliberty_base
        return DEFAULT_ANILIBERTY_API

    def _get_aniliberty_bases(
        self, base_url: str | None, config: dict[str, Any]
    ) -> list[str]:
        primary = self._pick_aniliberty_api_base(base_url, config)
        raw_fb = (
            config.get("aniliberty_fallback_urls")
            or config.get("fallback_urls")
            or []
        )
        out = [primary]
        for u in self._parse_mirror_urls(raw_fb):
            norm = u if (u.endswith("/api/v1") or "/api/" in u) else f"{u}/api/v1"
            if norm not in out:
                out.append(norm)
        return out

    async def _aniliberty_get_with_failover(
        self,
        client: httpx.AsyncClient,
        api_bases: list[str],
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> tuple[httpx.Response | None, str, Exception | None]:
        last_exc: Exception | None = None
        last_resp: httpx.Response | None = None
        active_base = api_bases[0] if api_bases else DEFAULT_ANILIBERTY_API
        rel_path = path if path.startswith("/") else f"/{path}"

        for idx, base in enumerate(api_bases):
            active_base = base
            try:
                resp = await client.get(
                    f"{base}{rel_path}",
                    params=params,
                    headers=headers,
                    timeout=timeout,
                )
                last_resp = resp
                if resp.status_code in FAILOVER_HTTP_STATUSES and idx + 1 < len(api_bases):
                    logger.warning(
                        "AniLiberty mirror %s returned HTTP %s, failing over to next mirror",
                        base,
                        resp.status_code,
                    )
                    continue
                return resp, base, None
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if idx + 1 < len(api_bases):
                    logger.warning(
                        "AniLiberty mirror %s failed (%s), failing over to next mirror",
                        base,
                        exc,
                    )
                    continue
                return None, base, exc
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(api_bases):
                    continue
                return None, base, exc
        return last_resp, active_base, last_exc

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
    def _extract_al_candidate_meta(rel: dict[str, Any]) -> dict[str, Any]:
        alias = str(rel.get("alias") or rel.get("code") or rel.get("id") or "").strip()
        name_raw = rel.get("name") or rel.get("names")
        title_ru = ""
        title_orig = ""
        alt_names: list[str] = []
        if isinstance(name_raw, dict):
            title_ru = str(name_raw.get("main") or name_raw.get("ru") or "").strip()
            title_orig = str(name_raw.get("english") or name_raw.get("en") or "").strip()
            alt = str(name_raw.get("alternative") or "").strip()
            if alt:
                alt_names.append(alt)
        elif isinstance(name_raw, str):
            title_ru = name_raw.strip()
            title_orig = str(rel.get("name_english") or "").strip()
        if not title_ru:
            title_ru = title_orig or alias

        type_raw = rel.get("type")
        type_str = (
            str(type_raw.get("value") or type_raw.get("description") or "")
            if isinstance(type_raw, dict)
            else str(type_raw or "TV")
        )
        norm_type = normalize_release_type(type_str, fallback_content_type="SERIES")

        year_raw = rel.get("year")
        cand_year = int(year_raw) if str(year_raw or "").isdigit() else extract_year_from_text(title_ru)

        eps_raw = rel.get("episodes")
        eps_total = rel.get("episodes_total")
        if isinstance(eps_raw, list) and eps_raw:
            cand_eps: int | None = len(eps_raw)
        elif eps_total is not None and str(eps_total).isdigit():
            cand_eps = int(eps_total)
        else:
            cand_eps = None

        ext_ids: dict[str, Any] = {}
        shiki_raw = rel.get("shikimori") or rel.get("shikimori_id")
        if isinstance(shiki_raw, dict) and shiki_raw.get("id"):
            ext_ids["shikimori_id"] = str(shiki_raw["id"])
        elif shiki_raw is not None and str(shiki_raw).strip().isdigit():
            ext_ids["shikimori_id"] = str(shiki_raw).strip()

        mal_raw = rel.get("mal_id") or rel.get("myanimelist_id")
        if mal_raw is not None and str(mal_raw).strip().isdigit():
            ext_ids["mal_id"] = int(str(mal_raw).strip())

        return {
            "alias": alias,
            "title": title_ru,
            "original_title": title_orig or None,
            "alt_names": alt_names,
            "year": cand_year,
            "content_type": norm_type or "TV",
            "episodes_count": cand_eps,
            "external_ids": ext_ids,
        }

    @staticmethod
    def _ctx_external_ids_dict(ctx: PlaybackContextDTO | None) -> dict[str, Any]:
        if ctx is None or ctx.external_ids is None:
            return {}
        out: dict[str, Any] = {}
        for k in ("imdb_id", "tmdb_id", "kp_id", "shikimori_id", "mal_id"):
            v = getattr(ctx.external_ids, k, None)
            if v is not None and str(v).strip():
                out[k] = v
        return out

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
    def _collect_aniliberty_hls_candidates(ep: dict[str, Any]) -> list[tuple[int, str]]:
        candidates: list[tuple[int, str]] = []
        seen_heights: set[int] = set()
        for h, key in ((1080, "hls_1080"), (720, "hls_720"), (480, "hls_480")):
            val = ep.get(key)
            if isinstance(val, str) and val.strip() and h not in seen_heights:
                seen_heights.add(h)
                candidates.append((h, val.strip()))
        # Support nested dict shapes e.g. ep["hls"]["1080"]
        hls_obj = ep.get("hls")
        if isinstance(hls_obj, dict) and not candidates:
            for h, key in ((1080, "fhd"), (1080, "1080"), (720, "hd"), (720, "720"), (480, "sd"), (480, "480")):
                val = hls_obj.get(key)
                if isinstance(val, str) and val.strip() and h not in seen_heights:
                    seen_heights.add(h)
                    candidates.append((h, val.strip()))
        candidates.sort(key=lambda x: x[0], reverse=True)
        return candidates

    @classmethod
    def _pick_aniliberty_hls(
        cls, ep: dict[str, Any], max_height: int
    ) -> tuple[str, str | None, int]:
        candidates = cls._collect_aniliberty_hls_candidates(ep)
        if not candidates:
            raise StreamNotFoundError("AniLiberty episode has no HLS stream URLs")

        under_cap = [c for c in candidates if c[0] <= max_height]
        chosen = max(under_cap, key=lambda x: x[0]) if under_cap else min(candidates, key=lambda x: x[0])
        fallbacks = [c for c in candidates if c[0] < chosen[0]]
        fallback_url = max(fallbacks, key=lambda x: x[0])[1] if fallbacks else None
        return chosen[1], fallback_url, chosen[0]

    async def _search_aniliberty_raw_items(
        self,
        client: httpx.AsyncClient,
        api_bases: list[str],
        queries: list[str],
    ) -> tuple[list[dict[str, Any]], str]:
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}
        collected: list[dict[str, Any]] = []
        seen_aliases: set[str] = set()
        active_base = api_bases[0] if api_bases else DEFAULT_ANILIBERTY_API

        for q in queries:
            if not q or not q.strip():
                continue
            resp, active_base, _exc = await self._aniliberty_get_with_failover(
                client,
                api_bases,
                "/app/search/releases",
                params={"query": q.strip()},
                headers=headers,
            )
            if resp is not None and resp.status_code == 404:
                resp, active_base, _exc = await self._aniliberty_get_with_failover(
                    client,
                    api_bases,
                    "/anime/catalog/releases",
                    params={"f[search]": q.strip()},
                    headers=headers,
                )
            if resp is None:
                continue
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
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                key = str(item.get("alias") or item.get("code") or item.get("id") or "").strip()
                if key and key in seen_aliases:
                    continue
                if key:
                    seen_aliases.add(key)
                collected.append(item)
        return collected, active_base

    async def _fetch_aniliberty_release(
        self,
        client: httpx.AsyncClient,
        api_base: str | list[str],
        *,
        alias: str | None,
        queries: list[str],
        ctx: PlaybackContextDTO | None = None,
    ) -> tuple[dict[str, Any] | None, float, str | None]:
        api_bases = api_base if isinstance(api_base, list) else [api_base]
        headers = {"Accept": "application/json", "User-Agent": "BeaconMedia/1.0"}

        if alias:
            resp, _used_base, _exc = await self._aniliberty_get_with_failover(
                client, api_bases, f"/anime/releases/{alias}", headers=headers
            )
            if resp is not None and resp.status_code == 200:
                rel = self._extract_release_payload(resp.json())
                if rel is not None:
                    meta = self._extract_al_candidate_meta(rel)
                    return rel, 1.0, meta["title"]

        raw_items, active_base = await self._search_aniliberty_raw_items(
            client, api_bases, queries
        )
        if not raw_items:
            return None, 0.0, None

        # Strict candidate scoring — NEVER blindly select results[0]
        target_ext = self._ctx_external_ids_dict(ctx)
        scored_items: list[tuple[int, float, dict[str, Any], dict[str, Any]]] = []
        for item in raw_items:
            meta = self._extract_al_candidate_meta(item)
            if ctx is not None:
                sc, conf, _reasons = score_release_candidate(
                    target_title=ctx.title,
                    target_original=ctx.original_title,
                    target_romaji=ctx.romaji_title,
                    target_year=ctx.year or None,
                    target_content_type=ctx.content_type,
                    target_content_kind=ctx.content_kind,
                    target_episodes_count=ctx.episodes_count or None,
                    target_season_number=ctx.season_number or None,
                    target_external_ids=target_ext,
                    cand_title=meta["title"],
                    cand_original=meta["original_title"],
                    cand_alt_names=meta["alt_names"],
                    cand_year=meta["year"],
                    cand_type=meta["content_type"],
                    cand_episodes_count=meta["episodes_count"],
                    cand_external_ids=meta["external_ids"],
                )
            else:
                q_main = queries[0] if queries else ""
                sc, conf, _reasons = score_release_candidate(
                    target_title=q_main,
                    cand_title=meta["title"],
                    cand_original=meta["original_title"],
                    cand_alt_names=meta["alt_names"],
                    cand_year=meta["year"],
                    cand_type=meta["content_type"],
                    cand_episodes_count=meta["episodes_count"],
                    cand_external_ids=meta["external_ids"],
                )
            scored_items.append((sc, conf, item, meta))

        scored_items.sort(key=lambda x: (-x[0], -x[1]))
        best_sc, best_conf, best_item, best_meta = scored_items[0]
        if best_sc < MIN_AUTO_MATCH_SCORE:
            logger.info(
                "AniLiberty rejected weak top candidate '%s' (score=%d, conf=%.2f) for '%s'",
                best_meta["title"],
                best_sc,
                best_conf,
                ctx.title if ctx else (queries[0] if queries else ""),
            )
            return None, 0.0, None

        if isinstance(best_item.get("episodes"), list) and best_item["episodes"]:
            return best_item, best_conf, best_meta["title"]

        found_alias = best_item.get("alias") or best_item.get("id")
        if found_alias:
            det_resp, _b, _e = await self._aniliberty_get_with_failover(
                client, [active_base, *[b for b in api_bases if b != active_base]], f"/anime/releases/{found_alias}", headers=headers
            )
            if det_resp is not None and det_resp.status_code == 200:
                rel = self._extract_release_payload(det_resp.json())
                if rel is not None:
                    return rel, best_conf, best_meta["title"]
        return best_item, best_conf, best_meta["title"]

    async def _resolve_aniliberty(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        api_base: str | list[str],
    ) -> ResolvedStreamDTO:
        alias = ctx.external_ids.aniliberty_alias if ctx.external_ids else None
        queries = [q for q in (ctx.title, ctx.romaji_title, ctx.original_title) if q]
        release, match_conf, match_label = await self._fetch_aniliberty_release(
            client, api_base, alias=alias, queries=queries, ctx=ctx
        )
        if release is None:
            raise StreamNotFoundError("Точный релиз не найден на AniLiberty")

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
            # Allow positional fallback only when episodes lack explicit ordinal numbering
            has_ordinals = any(
                isinstance(e, dict) and (e.get("ordinal") is not None or e.get("number") is not None)
                for e in episodes
            )
            if not has_ordinals:
                target_ep = episodes[wanted_ord - 1]
        if target_ep is None:
            raise StreamNotFoundError(
                f"Серия {wanted_ord} не найдена в релизе AniLiberty (доступно серий: {len(episodes)})"
            )

        upstream, fallback, height = self._pick_aniliberty_hls(target_ep, ctx.max_height)
        intro_start, intro_end, credits_start = self._extract_timing_pair(target_ep)
        discovered_alias = release.get("alias") or release.get("id")
        ext_updates: dict[str, Any] = {}
        # Persist external ID ONLY when confident (or already explicitly bound)
        if discovered_alias and not alias and match_conf >= MIN_PERSIST_CONFIDENCE:
            ext_updates["aniliberty_alias"] = str(discovered_alias)
            ext_updates["match_source"] = "aniliberty"
            ext_updates["match_label"] = match_label or str(discovered_alias)
            ext_updates["match_confidence"] = round(match_conf, 3)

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

        if "url" in inspect.signature(extract_fn).parameters:
            direct_url = (
                str(ctx.external_episode_id).strip()
                if ctx.external_episode_id and str(ctx.external_episode_id).startswith(("http://", "https://"))
                else ""
            )
            if not direct_url:
                raise StreamNotFoundError("anime-dl-core требует прямую ссылку плеера (Kodik/Sibnet)")
            raw_res = await _call_nonblocking_bounded(
                extract_fn, direct_url, timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC
            )
            streams = getattr(raw_res, "streams", None) or []
            if not streams:
                raise StreamNotFoundError("anime-dl-core не вернул поток по ссылке")
            best = streams[0]
            res = {
                "url": str(getattr(best, "url", "") or ""),
                "height": int(getattr(best, "quality", None) or 720),
                "headers": dict(getattr(best, "headers", None) or {}),
            }
        else:

            try:
                res = await _call_nonblocking_bounded(
                    extract_fn,
                    title=ctx.title,
                    original_title=ctx.original_title or ctx.romaji_title,
                    season=ctx.season_number,
                    episode=ctx.episode_number,
                    shikimori_id=ctx.external_ids.shikimori_id if ctx.external_ids else None,
                    preferred_voiceovers=ctx.preferred_voiceovers,
                    max_height=ctx.max_height,
                    timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError as exc:
                raise StreamNotFoundError("anime-dl-core превысил таймаут извлечения") from exc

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
    # Optional HdRezkaApi adapter with configurable mirror URL (rezka_url)
    # ------------------------------------------------------------------

    @staticmethod
    def _pick_rezka_mirror(
        base_url: str | None, config: dict[str, Any]
    ) -> str | None:
        explicit = str(
            config.get("rezka_url") or config.get("rezka_mirror") or ""
        ).strip()
        if explicit:
            return explicit.rstrip("/")
        if base_url and "anilib" not in base_url.lower():
            cleaned = base_url.strip().rstrip("/")
            if cleaned:
                return cleaned
        return None

    def _get_rezka_mirrors(
        self, base_url: str | None, config: dict[str, Any]
    ) -> list[str]:
        primary = self._pick_rezka_mirror(base_url, config)
        out: list[str] = [primary] if primary else []
        for u in self._parse_mirror_urls(config.get("rezka_fallback_urls")):
            if u not in out:
                out.append(u)
        return out

    def _resolve_hdrezka_classes(self, mod: Any) -> tuple[Any | None, Any | None]:
        rezka_cls = getattr(mod, "HdRezka", None) or getattr(mod, "HdRezkaApi", None)
        if rezka_cls is None and self._hdrezka_override is None:
            api_sub = _try_import("HdRezkaApi.api")
            if api_sub is not None:
                rezka_cls = getattr(api_sub, "HdRezkaApi", None) or getattr(
                    api_sub, "HdRezka", None
                )

        search_cls = getattr(mod, "HdRezkaSearch", None)
        if search_cls is None and self._hdrezka_override is None:
            search_sub = _try_import("HdRezkaApi.search")
            if search_sub is not None:
                search_cls = getattr(search_sub, "HdRezkaSearch", None)
        return rezka_cls, search_cls

    @staticmethod
    def _normalize_match_text(text: str | None) -> str:
        if not text:
            return ""
        cleaned = str(text).casefold().replace("ё", "е")
        return _NON_ALNUM_RE.sub(" ", cleaned).strip()

    @staticmethod
    def _extract_year_from_text(text: str | None) -> int | None:
        if not text:
            return None
        m = _YEAR_RE.search(str(text))
        return int(m.group(1)) if m else None

    @staticmethod
    def _normalize_rezka_url(
        raw_url: str | None, mirror_url: str | None
    ) -> str | None:
        if not raw_url:
            return None
        val = str(raw_url).strip()
        if not val:
            return None
        if val.startswith("/") and mirror_url:
            val = urljoin(f"{mirror_url.rstrip('/')}/", val)
        parsed = urlparse(val)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        return val

    @staticmethod
    def _extract_imdb_id_from_obj(obj: Any) -> str | None:
        if obj is None:
            return None
        candidates: list[str] = []
        if isinstance(obj, str):
            candidates.append(obj)
        elif isinstance(obj, dict):
            for key in ("imdb_id", "imdb", "imdb_url", "info", "description", "html"):
                v = obj.get(key)
                if isinstance(v, str) and v:
                    candidates.append(v)
        else:
            for attr in ("imdb_id", "imdb", "imdb_url", "info"):
                try:
                    v = getattr(obj, attr, None)
                    if isinstance(v, str) and v:
                        candidates.append(v)
                except Exception:
                    continue
            try:
                page = getattr(obj, "page", None)
                if isinstance(page, str):
                    candidates.append(page)
                elif page is not None:
                    page_text = getattr(page, "text", None)
                    if isinstance(page_text, str):
                        candidates.append(page_text)
            except Exception:
                pass
            try:
                soup = getattr(obj, "soup", None)
                if soup is not None:
                    candidates.append(str(soup))
            except Exception:
                pass

        for text in candidates:
            m = _IMDB_ID_RE.search(text)
            if m:
                return m.group(1).lower()
        return None

    @staticmethod
    def _build_rezka_search_queries(ctx: PlaybackContextDTO) -> list[str]:
        raw_queries: list[str] = []
        year_str = str(ctx.year) if ctx.year and ctx.year > 1800 else ""

        if ctx.title and ctx.title.strip():
            raw_queries.append(ctx.title.strip())
        if ctx.original_title and ctx.original_title.strip():
            raw_queries.append(ctx.original_title.strip())
        if ctx.title and ctx.title.strip() and year_str and year_str not in ctx.title:
            raw_queries.append(f"{ctx.title.strip()} {year_str}")
        if (
            ctx.original_title
            and ctx.original_title.strip()
            and year_str
            and year_str not in ctx.original_title
        ):
            raw_queries.append(f"{ctx.original_title.strip()} {year_str}")
        if ctx.romaji_title and ctx.romaji_title.strip():
            raw_queries.append(ctx.romaji_title.strip())
        if ctx.external_ids and ctx.external_ids.imdb_id:
            raw_queries.append(ctx.external_ids.imdb_id.strip())

        deduped: list[str] = []
        seen: set[str] = set()
        for q in raw_queries:
            key = q.casefold()
            if key not in seen:
                seen.add(key)
                deduped.append(q)
        return deduped

    def _extract_rezka_candidate_fields(
        self, item: Any, mirror_url: str | None
    ) -> dict[str, Any] | None:
        if isinstance(item, str):
            raw_url = item
            cand_title = ""
            cand_orig = ""
            cand_info = ""
            cand_year_raw: Any = None
            cand_type = ""
            cand_eps: Any = None
            cand_imdb = self._extract_imdb_id_from_obj(item)
        elif isinstance(item, dict):
            raw_url = str(
                item.get("url")
                or item.get("link")
                or item.get("href")
                or item.get("rezka_url")
                or ""
            )
            cand_title = str(item.get("title") or item.get("name") or "").strip()
            cand_orig = str(
                item.get("original_title")
                or item.get("orig_title")
                or item.get("origName")
                or item.get("name_original")
                or item.get("subtitle")
                or ""
            ).strip()
            cand_info = str(
                item.get("info")
                or item.get("description")
                or item.get("details")
                or item.get("extra")
                or ""
            ).strip()
            cand_year_raw = item.get("year")
            cand_type = str(item.get("type") or item.get("category") or "").strip()
            cand_eps = item.get("episodes_count") or item.get("episodes")
            cand_imdb = self._extract_imdb_id_from_obj(item)
        else:
            raw_url = str(
                getattr(item, "url", None) or getattr(item, "link", None) or ""
            )
            cand_title = str(
                getattr(item, "title", None) or getattr(item, "name", None) or ""
            ).strip()
            cand_orig = str(
                getattr(item, "original_title", None)
                or getattr(item, "origName", None)
                or getattr(item, "subtitle", None)
                or ""
            ).strip()
            cand_info = str(
                getattr(item, "info", None)
                or getattr(item, "description", None)
                or ""
            ).strip()
            cand_year_raw = getattr(item, "year", None)
            cand_type = str(
                getattr(item, "type", None) or getattr(item, "category", None) or ""
            ).strip()
            cand_eps = getattr(item, "episodes_count", None)
            cand_imdb = self._extract_imdb_id_from_obj(item)

        url = self._normalize_rezka_url(raw_url, mirror_url)
        if not url:
            return None

        cand_year: int | None = None
        if cand_year_raw is not None and str(cand_year_raw).strip().isdigit():
            cand_year = int(str(cand_year_raw).strip())
        if cand_year is None:
            cand_year = (
                self._extract_year_from_text(cand_info)
                or self._extract_year_from_text(cand_title)
                or self._extract_year_from_text(urlparse(url).path)
            )

        url_path = urlparse(url).path.lower()
        if not cand_type:
            if "/films/" in url_path:
                cand_type = "MOVIE"
            elif "/series/" in url_path or "/animation/" in url_path or "/cartoons/" in url_path:
                cand_type = "TV"

        return {
            "url": url,
            "title": cand_title or urlparse(url).path.rsplit("/", 1)[-1],
            "original_title": cand_orig or None,
            "info": cand_info,
            "year": cand_year,
            "type": normalize_release_type(cand_type),
            "episodes_count": int(cand_eps) if isinstance(cand_eps, int) else None,
            "imdb_id": cand_imdb,
        }

    def _score_rezka_candidate(
        self,
        item: Any,
        ctx: PlaybackContextDTO,
        mirror_url: str | None,
    ) -> tuple[int, str, bool] | None:
        fields = self._extract_rezka_candidate_fields(item, mirror_url)
        if fields is None:
            return None

        cand_ext = {"imdb_id": fields["imdb_id"]} if fields["imdb_id"] else {}
        sc, _conf, reasons = score_release_candidate(
            target_title=ctx.title,
            target_original=ctx.original_title,
            target_romaji=ctx.romaji_title,
            target_year=ctx.year or None,
            target_content_type=ctx.content_type,
            target_content_kind=ctx.content_kind,
            target_episodes_count=ctx.episodes_count or None,
            target_season_number=ctx.season_number or None,
            target_external_ids=self._ctx_external_ids_dict(ctx),
            cand_title=fields["title"],
            cand_original=fields["original_title"],
            cand_year=fields["year"],
            cand_type=fields["type"],
            cand_episodes_count=fields["episodes_count"],
            cand_external_ids=cand_ext,
            cand_info=f"{fields['info']} {urlparse(fields['url']).path}",
        )
        imdb_matched = "id:imdb_id" in reasons
        return sc, fields["url"], imdb_matched

    async def _search_hdrezka_html(
        self,
        client: httpx.AsyncClient,
        mirror_url: str,
        query: str,
    ) -> list[dict[str, Any]]:
        """Lightweight HTML search fallback via selectolax when HdRezkaSearch is unavailable."""
        html_parser_mod = _try_import("selectolax.parser")
        if html_parser_mod is None:
            return []
        parser_cls = getattr(html_parser_mod, "HTMLParser", None)
        if parser_cls is None:
            return []

        try:
            resp = await client.get(
                f"{mirror_url.rstrip('/')}/search/",
                params={"do": "search", "subaction": "search", "q": query},
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) BeaconMedia/1.0",
                    "Referer": f"{mirror_url.rstrip('/')}/",
                },
                timeout=5.0,
            )
            if resp.status_code >= 400:
                return []
            tree = parser_cls(resp.text)
            items: list[dict[str, Any]] = []
            for card in tree.css(".b-content__inline_item"):
                data_url = card.attributes.get("data-url")
                link_node = card.css_first(".b-content__inline_item-link a")
                href = data_url or (
                    link_node.attributes.get("href") if link_node is not None else None
                )
                if not href:
                    continue
                title_text = link_node.text(strip=True) if link_node is not None else ""
                info_node = card.css_first(".b-content__inline_item-link div")
                info_text = info_node.text(strip=True) if info_node is not None else ""
                items.append(
                    {
                        "title": title_text,
                        "url": href,
                        "info": info_text,
                    }
                )
            return items
        except Exception as exc:
            logger.debug("HDRezka HTML search fallback failed for '%s': %s", query, exc)
            return []

    def _extract_hdrezka_stream_sync(
        self,
        api_obj: Any,
        target_url: str,
        ctx: PlaybackContextDTO,
    ) -> dict[str, Any]:
        try:
            translators = getattr(api_obj, "translators", {}) or {}
        except AttributeError as exc:
            raise StreamNotFoundError(
                f"HDRezka вернул некорректный HTML/DOM при чтении озвучек ({exc})"
            ) from exc
        tr_entries: list[tuple[str, Any]] = []
        if isinstance(translators, dict):
            for k, v in translators.items():
                k_is_id = isinstance(k, int) or (isinstance(k, str) and k.strip().isdigit())
                v_is_id = isinstance(v, int) or (isinstance(v, str) and v.strip().isdigit())
                if k_is_id and not v_is_id:
                    # Shape: {translator_id: translator_name}
                    tr_entries.append((str(v).strip(), k))
                elif v_is_id and not k_is_id:
                    # Shape: {translator_name: translator_id}
                    tr_entries.append((str(k).strip(), v))
                else:
                    tr_entries.append((str(k).strip(), v if v is not None else k))
        elif isinstance(translators, (list, tuple)):
            for item in translators:
                tr_entries.append((str(item), item))

        chosen_tr_name: str | None = None
        chosen_tr_arg: Any = None
        if tr_entries and ctx.preferred_voiceovers:
            wants_original = any(
                is_original_japanese_audio_label(p) or str(p).strip().upper() == "ORIGINAL"
                for p in ctx.preferred_voiceovers
            )
            if wants_original:
                # Prefer clean Original / Japanese track (without forced dub) first
                for tr_name, tr_arg in tr_entries:
                    low_tr = tr_name.casefold()
                    if is_original_japanese_audio_label(tr_name) and "суб" not in low_tr and "sub" not in low_tr:
                        chosen_tr_name = tr_name
                        chosen_tr_arg = tr_arg
                        break
                if chosen_tr_name is None:
                    for tr_name, tr_arg in tr_entries:
                        if is_original_japanese_audio_label(tr_name):
                            chosen_tr_name = tr_name
                            chosen_tr_arg = tr_arg
                            break
            if chosen_tr_name is None:
                for pref in ctx.preferred_voiceovers:
                    pref_low = pref.casefold()
                    for tr_name, tr_arg in tr_entries:
                        if pref_low in tr_name.casefold():
                            chosen_tr_name = tr_name
                            chosen_tr_arg = tr_arg
                            break
                    if chosen_tr_name:
                        break
        if chosen_tr_name is None and tr_entries:
            chosen_tr_name, chosen_tr_arg = tr_entries[0]

        try:
            if ctx.content_type == "MOVIE":
                stream = (
                    api_obj.getStream(translation=chosen_tr_arg)
                    if chosen_tr_arg is not None
                    else api_obj.getStream()
                )
            else:
                season = ctx.season_number or 1
                episode = ctx.episode_number or 1
                stream = (
                    api_obj.getStream(season, episode, translation=chosen_tr_arg)
                    if chosen_tr_arg is not None
                    else api_obj.getStream(season, episode)
                )
            videos = getattr(stream, "videos", {}) or {}
        except AttributeError as exc:
            raise StreamNotFoundError(
                f"HDRezka вернул некорректный HTML/DOM при извлечении потока ({exc})"
            ) from exc
        candidates: list[tuple[int, str]] = []
        for q_label, q_urls in videos.items():
            digits = "".join(ch for ch in str(q_label) if ch.isdigit())
            h = int(digits) if digits else 720
            raw_list = (
                list(q_urls)
                if isinstance(q_urls, (list, tuple))
                else [q_urls]
            )
            valid_urls: list[str] = []
            for raw_u in raw_list:
                u_str = str(raw_u or "").strip()
                if not u_str.startswith(("http://", "https://")):
                    continue
                if ctx.require_tv_compatible and is_tv_incompatible_release(
                    f"{q_label} {u_str}", max_height=ctx.max_height
                ):
                    continue
                valid_urls.append(u_str)
            if not valid_urls:
                continue
            hls_first = [u for u in valid_urls if ".m3u8" in u.lower()]
            picked = hls_first[0] if hls_first else valid_urls[0]
            candidates.append((h, picked))

        if not candidates:
            return {
                "url": "",
                "fallback_url": None,
                "height": 0,
                "studio": chosen_tr_name or "HDRezka",
                "target_url": target_url,
                "subtitles": [],
            }

        under_cap = [c for c in candidates if c[0] <= ctx.max_height]
        if under_cap:
            under_cap.sort(key=lambda x: x[0], reverse=True)
            best_h, best_url = under_cap[0]
            lower = [c for c in under_cap[1:] if c[0] < best_h]
            fallback_url = lower[0][1] if lower else None
        else:
            candidates.sort(key=lambda x: x[0])
            best_h, best_url = candidates[0]
            fallback_url = None

        subtitles_out: list[dict[str, str]] = []
        sub_obj = getattr(stream, "subtitles", None)
        sub_map = getattr(sub_obj, "subtitles", None) if sub_obj is not None else None
        if isinstance(sub_map, dict):
            for idx, (s_label, s_url) in enumerate(sub_map.items(), start=1):
                if isinstance(s_url, str) and s_url.startswith(("http://", "https://")):
                    sub_fmt = "srt" if s_url.lower().split("?")[0].endswith(".srt") else "vtt"
                    subtitles_out.append(
                        {
                            "id": f"rezka_sub_{idx}",
                            "label": str(s_label),
                            "lang": "ru" if "рус" in str(s_label).casefold() else "en",
                            "url": s_url,
                            "format": sub_fmt,
                        }
                    )

        return {
            "url": best_url,
            "fallback_url": fallback_url,
            "height": best_h,
            "studio": chosen_tr_name or "HDRezka",
            "chosen_tr_arg": chosen_tr_arg,
            "all_candidates": sorted(candidates, key=lambda x: x[0], reverse=True),
            "translators": tr_entries,
            "target_url": target_url,
            "subtitles": subtitles_out,
        }

    async def _fetch_hdrezka_extraction(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        mirror_urls: str | list[str] | None,
    ) -> tuple[dict[str, Any], float, str, str | None]:
        mod = self._get_hdrezka()
        if mod is None:
            raise StreamNotFoundError("HdRezkaApi не установлен")

        rezka_cls, search_cls = self._resolve_hdrezka_classes(mod)
        if rezka_cls is None:
            raise StreamNotFoundError("HdRezkaApi класс не найден")

        mirrors = (
            [m for m in mirror_urls if m]
            if isinstance(mirror_urls, list)
            else ([mirror_urls] if mirror_urls else [])
        )
        primary_mirror = mirrors[0] if mirrors else None

        saved_url = (
            self._normalize_rezka_url(ctx.external_ids.rezka_url, primary_mirror)
            if ctx.external_ids and ctx.external_ids.rezka_url
            else None
        )
        res: dict[str, Any] | None = None
        last_extract_err: Exception | None = None
        winning_confidence = 1.0
        winning_label = ctx.title
        active_mirror = primary_mirror

        # 1. Fast path: reuse saved title_external_ids.rezka_url across primary + fallback mirrors
        if saved_url:
            candidate_saved_urls = [saved_url]
            s_parsed = urlparse(saved_url)
            for m_url in mirrors:
                m_parsed = urlparse(m_url)
                if (
                    m_parsed.scheme in ("http", "https")
                    and m_parsed.netloc
                    and m_parsed.netloc != s_parsed.netloc
                ):
                    rewritten = f"{m_parsed.scheme}://{m_parsed.netloc}{s_parsed.path}"
                    if s_parsed.query:
                        rewritten = f"{rewritten}?{s_parsed.query}"
                    if rewritten not in candidate_saved_urls:
                        candidate_saved_urls.append(rewritten)

            for direct_url in candidate_saved_urls:
                try:
                    def _direct_extract(u: str = direct_url) -> dict[str, Any]:
                        api_obj = rezka_cls(u)
                        return self._extract_hdrezka_stream_sync(api_obj, u, ctx)

                    candidate_res = await _call_nonblocking_bounded(
                        _direct_extract,
                        timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                    )
                    if candidate_res.get("url"):
                        res = candidate_res
                        winning_confidence = 1.0
                        break
                except Exception as exc:
                    last_extract_err = exc
                    logger.debug("Saved rezka_url %s failed, will retry/search: %s", direct_url, exc)

        # 2. Search across configured mirrors with automatic failover
        if res is None:
            if not mirrors:
                if last_extract_err is not None:
                    raise StreamNotFoundError(
                        f"Сохранённый rezka_url недоступен и зеркало rezka_url не задано: {last_extract_err}"
                    )
                raise StreamNotFoundError("Зеркало HDRezka (rezka_url) не задано")

            queries = self._build_rezka_search_queries(ctx)
            if not queries:
                raise StreamNotFoundError("Нет названия или imdb_id для поиска на HDRezka")

            for m_url in mirrors:
                active_mirror = m_url
                scored_by_url: dict[str, tuple[int, bool, str]] = {}
                mirror_failed = False

                for q in queries:
                    found: list[Any] = []
                    if search_cls is not None:
                        def _search_sync(query_str: str = q, mirror: str = m_url) -> list[Any]:
                            searcher = search_cls(mirror.rstrip("/"))
                            raw_res = searcher(query_str)
                            return list(raw_res) if isinstance(raw_res, (list, tuple)) else []

                        try:
                            found = await _call_nonblocking_bounded(
                                _search_sync,
                                timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                            )
                        except Exception as exc:
                            logger.warning("HdRezkaSearch failed on mirror %s for '%s': %s", m_url, q, exc)
                            mirror_failed = True
                            break
                    else:
                        found = await self._search_hdrezka_html(client, m_url, q)

                    for item in found:
                        fields = self._extract_rezka_candidate_fields(item, m_url)
                        scored = self._score_rezka_candidate(item, ctx, m_url)
                        if scored is None or fields is None:
                            continue
                        sc, c_url, imdb_ok = scored
                        prev = scored_by_url.get(c_url)
                        if prev is None or sc > prev[0]:
                            scored_by_url[c_url] = (sc, imdb_ok, fields["title"])

                    if any(imdb_ok for _sc, imdb_ok, _t in scored_by_url.values()):
                        break
                    if scored_by_url and max(sc for sc, _ok, _t in scored_by_url.values()) >= 175:
                        break

                if mirror_failed or not scored_by_url:
                    continue

                ranked = sorted(
                    ((sc, imdb_ok, u, lbl) for u, (sc, imdb_ok, lbl) in scored_by_url.items()),
                    key=lambda x: (-x[0], x[2]),
                )
                ctx_imdb = (
                    ctx.external_ids.imdb_id.strip().lower()
                    if ctx.external_ids and ctx.external_ids.imdb_id
                    else None
                )
                norm_orig = self._normalize_match_text(ctx.original_title)
                inspect_limit = (
                    min(3, len(ranked))
                    if (ctx_imdb and not ranked[0][1] and len(ranked) > 1)
                    else 1
                )

                def _select_and_extract_sync() -> tuple[dict[str, Any], int, str] | None:
                    best_choice: tuple[int, str, str, Any] | None = None
                    for base_sc, imdb_ok, cand_url, cand_lbl in ranked[:inspect_limit]:
                        try:
                            api_obj = rezka_cls(cand_url)
                        except Exception as exc:
                            logger.debug("Failed to open HDRezka candidate %s: %s", cand_url, exc)
                            continue

                        adj_sc = base_sc
                        if ctx_imdb and not imdb_ok:
                            try:
                                page_imdb = self._extract_imdb_id_from_obj(api_obj)
                            except AttributeError:
                                page_imdb = None
                            if page_imdb:
                                if page_imdb == ctx_imdb:
                                    adj_sc += 300
                                    best_choice = (adj_sc, cand_url, cand_lbl, api_obj)
                                    break
                                adj_sc -= 200

                        if norm_orig:
                            try:
                                raw_orig = (
                                    getattr(api_obj, "origName", None)
                                    or getattr(api_obj, "original_title", None)
                                )
                            except AttributeError:
                                raw_orig = None
                            page_orig = self._normalize_match_text(raw_orig)
                            if page_orig and (
                                page_orig == norm_orig or norm_orig in page_orig
                            ):
                                adj_sc += 40

                        if best_choice is None or adj_sc > best_choice[0]:
                            best_choice = (adj_sc, cand_url, cand_lbl, api_obj)

                    if best_choice is None or best_choice[0] < MIN_AUTO_MATCH_SCORE:
                        return None

                    final_sc, winning_url, win_lbl, winning_api = best_choice
                    extracted = self._extract_hdrezka_stream_sync(winning_api, winning_url, ctx)
                    return extracted, final_sc, win_lbl

                try:
                    picked = await _call_nonblocking_bounded(
                        _select_and_extract_sync,
                        timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                    )
                except asyncio.TimeoutError:
                    logger.warning("HdRezka extraction timed out on mirror %s", m_url)
                    picked = None
                except (AttributeError, StreamNotFoundError) as exc:
                    logger.warning(
                        "HdRezka broken HTML/DOM on mirror %s: %s",
                        m_url,
                        exc,
                    )
                    last_extract_err = exc
                    picked = None
                if picked is not None and picked[0].get("url"):
                    res, final_sc, winning_label = picked
                    winning_confidence = min(1.0, max(0.0, final_sc / 200.0))
                    break

        if not res or not res.get("url"):
            detail = f" ({last_extract_err})" if last_extract_err else ""
            raise StreamNotFoundError(f"Точный релиз не найден на зеркале HDRezka{detail}")
        return res, winning_confidence, winning_label, active_mirror

    async def _resolve_with_hdrezka(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        mirror_urls: str | list[str] | None,
    ) -> ResolvedStreamDTO:
        res, winning_confidence, winning_label, active_mirror = await self._fetch_hdrezka_extraction(
            client, ctx, mirror_urls
        )

        url = str(res["url"])
        winning_url = str(res["target_url"])
        fmt: Literal["HLS", "MP4"] = (
            "MP4"
            if ".mp4" in url.lower().split("?")[0] and ".m3u8" not in url.lower()
            else "HLS"
        )
        studio, audio_label, audio_type = detect_audio_metadata(
            str(res["studio"]),
            voices=[str(res["studio"])],
            preferred=ctx.preferred_voiceovers,
            default_studio="HDRezka",
        )

        ref_base = active_mirror or winning_url
        ref_parsed = urlparse(ref_base)
        referer = (
            f"{ref_parsed.scheme}://{ref_parsed.netloc}/"
            if ref_parsed.scheme in ("http", "https") and ref_parsed.netloc
            else "https://hdrezka.ag/"
        )

        ext_updates: dict[str, Any] = {}
        if winning_confidence >= MIN_PERSIST_CONFIDENCE:
            ext_updates = {
                "rezka_url": winning_url,
                "match_source": "hdrezka",
                "match_label": winning_label,
                "match_confidence": round(winning_confidence, 3),
            }

        return ResolvedStreamDTO(
            upstream_url=url,
            fallback_upstream_url=res.get("fallback_url"),
            format=fmt,
            resolution_height=int(res["height"] or 720),
            audio_label=audio_label,
            studio_name=studio,
            audio_type=audio_type,
            http_headers={
                "Referer": referer,
                "User-Agent": "BeaconMedia/1.0",
            },
            use_proxy=False,
            external_id_updates=ext_updates,
            subtitles=list(res.get("subtitles") or []),
        )

    async def find_match_candidates(
        self,
        ctx: PlaybackContextDTO,
        *,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search AniLiberty & HDRezka and return top-N scored release candidates for manual rebinding."""
        cfg = ctx.source_config or {}
        enable_al = bool(cfg.get("enable_aniliberty", True))
        enable_rezka = bool(cfg.get("enable_rezka", True))
        al_bases = self._get_aniliberty_bases(ctx.source_base_url, cfg)
        rezka_mirrors = self._get_rezka_mirrors(ctx.source_base_url, cfg)

        candidates: list[MatchCandidate] = []
        seen_keys: set[tuple[str, str]] = set()
        target_ext = self._ctx_external_ids_dict(ctx)

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            # 1. AniLiberty candidates
            if enable_al:
                al_queries = [q for q in (ctx.title, ctx.romaji_title, ctx.original_title) if q and q.strip()]
                try:
                    raw_items, _active_b = await self._search_aniliberty_raw_items(
                        client, al_bases, al_queries[:3]
                    )
                    for item in raw_items:
                        meta = self._extract_al_candidate_meta(item)
                        alias = meta["alias"]
                        if not alias or ("aniliberty", alias) in seen_keys:
                            continue
                        seen_keys.add(("aniliberty", alias))
                        sc, conf, reasons = score_release_candidate(
                            target_title=ctx.title,
                            target_original=ctx.original_title,
                            target_romaji=ctx.romaji_title,
                            target_year=ctx.year or None,
                            target_content_type=ctx.content_type,
                            target_content_kind=ctx.content_kind,
                            target_episodes_count=ctx.episodes_count or None,
                            target_season_number=ctx.season_number or None,
                            target_external_ids=target_ext,
                            cand_title=meta["title"],
                            cand_original=meta["original_title"],
                            cand_alt_names=meta["alt_names"],
                            cand_year=meta["year"],
                            cand_type=meta["content_type"],
                            cand_episodes_count=meta["episodes_count"],
                            cand_external_ids=meta["external_ids"],
                        )
                        candidates.append(
                            MatchCandidate(
                                source="aniliberty",
                                external_key=alias,
                                title=meta["title"],
                                original_title=meta["original_title"],
                                year=meta["year"],
                                content_type=meta["content_type"],
                                episodes_count=meta["episodes_count"],
                                url=f"https://aniliberty.top/anime/releases/release/{alias}",
                                score=sc,
                                confidence=conf,
                                matched_by=reasons,
                            )
                        )
                except Exception as exc:
                    logger.debug("AniLiberty candidate search failed: %s", exc)

            # 2. HDRezka candidates
            if enable_rezka and rezka_mirrors:
                rezka_mod = self._get_hdrezka()
                _rezka_cls, search_cls = (
                    self._resolve_hdrezka_classes(rezka_mod)
                    if rezka_mod is not None
                    else (None, None)
                )
                rezka_queries = self._build_rezka_search_queries(ctx)[:2]
                for m_url in rezka_mirrors:
                    found_any = False
                    for q in rezka_queries:
                        found: list[Any] = []
                        if search_cls is not None:
                            def _run_s(query_str: str = q, mirror: str = m_url) -> list[Any]:
                                return list(search_cls(mirror.rstrip("/"))(query_str) or [])

                            try:
                                found = await _call_nonblocking_bounded(
                                    _run_s,
                                    timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                                )
                            except Exception:
                                found = []
                        else:
                            found = await self._search_hdrezka_html(client, m_url, q)
                        if found:
                            found_any = True
                        for item in found:
                            fields = self._extract_rezka_candidate_fields(item, m_url)
                            if fields is None:
                                continue
                            c_url = fields["url"]
                            if ("hdrezka", c_url) in seen_keys:
                                continue
                            seen_keys.add(("hdrezka", c_url))
                            cand_ext = {"imdb_id": fields["imdb_id"]} if fields["imdb_id"] else {}
                            sc, conf, reasons = score_release_candidate(
                                target_title=ctx.title,
                                target_original=ctx.original_title,
                                target_romaji=ctx.romaji_title,
                                target_year=ctx.year or None,
                                target_content_type=ctx.content_type,
                                target_content_kind=ctx.content_kind,
                                target_episodes_count=ctx.episodes_count or None,
                                target_season_number=ctx.season_number or None,
                                target_external_ids=target_ext,
                                cand_title=fields["title"],
                                cand_original=fields["original_title"],
                                cand_year=fields["year"],
                                cand_type=fields["type"],
                                cand_episodes_count=fields["episodes_count"],
                                cand_external_ids=cand_ext,
                                cand_info=f"{fields['info']} {urlparse(c_url).path}",
                            )
                            candidates.append(
                                MatchCandidate(
                                    source="hdrezka",
                                    external_key=c_url,
                                    title=fields["title"],
                                    original_title=fields["original_title"],
                                    year=fields["year"],
                                    content_type=fields["type"] or ("MOVIE" if ctx.content_type == "MOVIE" else "TV"),
                                    episodes_count=fields["episodes_count"],
                                    url=c_url,
                                    score=sc,
                                    confidence=conf,
                                    matched_by=reasons,
                                )
                            )
                    if found_any:
                        break
        finally:
            if owns:
                await client.aclose()

        candidates.sort(key=lambda c: (-c.score, -c.confidence, c.title))
        return [c.to_dict() for c in candidates[: max(1, min(limit, 25))]]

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
                        await _call_nonblocking_bounded(
                            fn,
                            query=query,
                            content_kind=content_kind,
                            limit=limit,
                            base_url=base_url,
                            timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                        )
                        if query
                        else await _call_nonblocking_bounded(
                            fn,
                            content_kind=content_kind,
                            limit=limit,
                            base_url=base_url,
                            timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                        )
                    )
                    if isinstance(res, list):
                        for item in res[:limit]:
                            dto = self._adapter_item_to_dto(
                                item, default_kind=default_kind, prefix="ttl_adl_"
                            )
                            if dto is not None:
                                out.append(dto)
            except Exception as exc:
                logger.warning("anime_dl_core catalog/search adapter failed: %s", exc)

        rezka_mirror = self._pick_rezka_mirror(base_url, config)
        rezka_mod = self._get_hdrezka() if (enable_rezka and rezka_mirror) else None
        if rezka_mod is not None and rezka_mirror:
            try:
                if query:
                    _rezka_cls, search_cls = self._resolve_hdrezka_classes(rezka_mod)
                    if search_cls is not None:
                        def _run_rezka_search() -> list[Any]:
                            return list(search_cls(rezka_mirror.rstrip("/"))(query) or [])

                        found = await _call_nonblocking_bounded(
                            _run_rezka_search,
                            timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
                        )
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
                        found = await _call_nonblocking_bounded(
                            cat_fn,
                            rezka_mirror.rstrip("/"),
                            content_kind,
                            limit,
                            timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC,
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
            client = self._require_http_client(cfg)
            owns = self._owns_http_client(client)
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
            client = self._require_http_client(cfg)
            owns = self._owns_http_client(client)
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
        ext = (external_id or "").strip()
        if not ext:
            return None
        alias = ext[3:] if ext.startswith("al:") else ext
        client = self._require_http_client()
        owns = self._owns_http_client(client)
        api_base = self.aniliberty_base or DEFAULT_ANILIBERTY_API
        try:
            rel, _conf, _lbl = await self._fetch_aniliberty_release(
                client, api_base, alias=alias, queries=[]
            )
            if rel is None:
                return None
            return self._dto_from_aniliberty_release(rel, api_base)
        except Exception:
            return None
        finally:
            if owns:
                await client.aclose()

    async def probe_title_availability(self, ctx: PlaybackContextDTO) -> bool:
        """Lightweight background check: returns True if AniLiberty or HDRezka has a confident match."""
        if ctx.external_ids and (ctx.external_ids.aniliberty_alias or ctx.external_ids.rezka_url):
            return True
        candidates = await self.find_match_candidates(ctx, limit=3)
        return any(int(c.get("score") or 0) >= MIN_AUTO_MATCH_SCORE for c in candidates)

    async def get_episodes(self, external_id: str, season: int) -> list[EpisodeDTO]:
        if not external_id.startswith("al:"):
            return []
        alias = external_id[3:]
        client = self._require_http_client()
        owns = self.http_client is None
        try:
            rel, _conf, _lbl = await self._fetch_aniliberty_release(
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
        api_bases = self._get_aniliberty_bases(ctx.source_base_url, cfg)
        rezka_mirrors = self._get_rezka_mirrors(ctx.source_base_url, cfg)
        has_saved_rezka = bool(ctx.external_ids and ctx.external_ids.rezka_url)

        is_anime = (
            ctx.content_kind in ("ANIME", "DONGHUA")
            or bool(ctx.external_ids and (ctx.external_ids.aniliberty_alias or ctx.external_ids.shikimori_id))
        )

        wants_original_jp = any(
            is_original_japanese_audio_label(p) or str(p).strip().upper() == "ORIGINAL"
            for p in (ctx.preferred_voiceovers or [])
        )

        has_direct_adl_url = bool(
            ctx.external_episode_id and str(ctx.external_episode_id).startswith(("http://", "https://"))
        )
        last_err: Exception | None = None
        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            if is_anime:
                if wants_original_jp:
                    # Try extractors capable of Original Japanese audio first, then soft-fallback to AniLiberty
                    if enable_rezka and (rezka_mirrors or has_saved_rezka):
                        try:
                            return await self._resolve_with_hdrezka(client, ctx, rezka_mirrors)
                        except Exception as exc:
                            last_err = exc
                    if enable_adl and has_direct_adl_url and self._get_anime_dl() is not None:
                        try:
                            return await self._resolve_with_anime_dl_core(ctx)
                        except Exception as exc:
                            last_err = exc
                    if enable_al:
                        try:
                            return await self._resolve_aniliberty(client, ctx, api_bases)
                        except ProviderError as exc:
                            if exc.status_code in (401, 403):
                                raise
                            last_err = exc
                else:
                    if enable_al:
                        try:
                            return await self._resolve_aniliberty(client, ctx, api_bases)
                        except ProviderError as exc:
                            if exc.status_code in (401, 403):
                                raise
                            last_err = exc

                    if enable_adl and has_direct_adl_url:
                        try:
                            return await self._resolve_with_anime_dl_core(ctx)
                        except Exception as exc:
                            last_err = exc

                    if enable_rezka and (rezka_mirrors or has_saved_rezka):
                        try:
                            return await self._resolve_with_hdrezka(client, ctx, rezka_mirrors)
                        except Exception as exc:
                            last_err = exc
            else:
                # TMDB / non-anime cards (MOVIE, SERIES, DORAMA): resolve primarily via HDRezka mirror (rezka_url)
                if enable_rezka and (rezka_mirrors or has_saved_rezka):
                    try:
                        return await self._resolve_with_hdrezka(client, ctx, rezka_mirrors)
                    except Exception as exc:
                        last_err = exc

                if enable_adl and has_direct_adl_url and self._get_anime_dl() is not None:
                    try:
                        return await self._resolve_with_anime_dl_core(ctx)
                    except Exception as exc:
                        last_err = exc
        finally:
            if owns:
                await client.aclose()

        if isinstance(last_err, ProviderError):
            raise last_err
        raise StreamNotFoundError(str(last_err) if last_err else "Онлайн-экстракторы не нашли поток")

    # ------------------------------------------------------------------
    # Unified Aggregator Variant Collection (Stage 2)
    # ------------------------------------------------------------------

    async def _collect_aniliberty_variants(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        api_bases: list[str],
    ) -> list[StreamVariantDTO]:
        alias = ctx.external_ids.aniliberty_alias if ctx.external_ids else None
        queries = [q for q in (ctx.title, ctx.romaji_title, ctx.original_title) if q]
        release, match_conf, match_label = await self._fetch_aniliberty_release(
            client, api_bases, alias=alias, queries=queries, ctx=ctx
        )
        if release is None:
            return []

        episodes = release.get("episodes") or []
        if not isinstance(episodes, list) or not episodes:
            return []

        wanted_ord = 1 if ctx.content_type == "MOVIE" or ctx.episode_number <= 0 else ctx.episode_number
        target_ep: dict[str, Any] | None = None
        for ep in episodes:
            if not isinstance(ep, dict):
                continue
            ordinal = ep.get("ordinal") if ep.get("ordinal") is not None else ep.get("number")
            if ordinal is not None and int(float(ordinal)) == wanted_ord:
                target_ep = ep
                break
        if target_ep is None and len(episodes) >= wanted_ord:
            has_ordinals = any(
                isinstance(e, dict) and (e.get("ordinal") is not None or e.get("number") is not None)
                for e in episodes
            )
            if not has_ordinals:
                target_ep = episodes[wanted_ord - 1]
        if target_ep is None:
            return []

        hls_candidates = self._collect_aniliberty_hls_candidates(target_ep)
        if not hls_candidates:
            return []

        intro_start, intro_end, credits_start = self._extract_timing_pair(target_ep)
        discovered_alias = release.get("alias") or release.get("id")
        ext_updates: dict[str, Any] = {}
        if discovered_alias and not alias and match_conf >= MIN_PERSIST_CONFIDENCE:
            ext_updates["aniliberty_alias"] = str(discovered_alias)
            ext_updates["match_source"] = "aniliberty"
            ext_updates["match_label"] = match_label or str(discovered_alias)
            ext_updates["match_confidence"] = round(match_conf, 3)

        expires_mono = time.monotonic() + 1800.0
        variants: list[StreamVariantDTO] = []
        for height, hls_url in hls_candidates:
            variants.append(
                StreamVariantDTO(
                    variant_id=make_variant_id(
                        "http",
                        ctx.source_id or "aniliberty",
                        f"al:{discovered_alias or ctx.title_id or ctx.title}:ep{wanted_ord}:{height}p",
                    ),
                    transport="http",
                    source_id=ctx.source_id or "online_extractors",
                    source_name="AniLiberty",
                    provider_key=self.provider_key,
                    studio_key="aniliberty",
                    studio_name="AniLiberty",
                    audio_type="DUB",
                    language="ru",
                    resolution_height=height,
                    quality_label=quality_label_for_height(height),
                    container="hls",
                    stream_url=hls_url,
                    headers={"User-Agent": "BeaconMedia/1.0"},
                    raw_title=f"{match_label or ctx.title} Ep.{wanted_ord} {height}p AniLiberty",
                    use_proxy=False,
                    intro_start_sec=intro_start,
                    intro_end_sec=intro_end,
                    credits_start_sec=credits_start,
                    url_expires_mono=expires_mono,
                    external_id_updates=dict(ext_updates),
                    score=round(match_conf * 100.0, 2),
                )
            )
        return variants

    async def _collect_hdrezka_variants(
        self,
        client: httpx.AsyncClient,
        ctx: PlaybackContextDTO,
        rezka_mirrors: list[str],
    ) -> list[StreamVariantDTO]:
        try:
            res, winning_confidence, winning_label, active_mirror = await self._fetch_hdrezka_extraction(
                client, ctx, rezka_mirrors
            )
        except AttributeError as exc:
            logger.warning("HDRezka collect_variants DOM parse error for '%s': %s", ctx.title, exc)
            return []
        except StreamNotFoundError as exc:
            logger.warning("HDRezka collect_variants skipped for '%s': %s", ctx.title, exc)
            return []
        except Exception as exc:
            logger.warning("HDRezka collect_variants failed for '%s': %s", ctx.title, exc)
            return []

        winning_url = str(res["target_url"])
        ref_base = active_mirror or winning_url
        ref_parsed = urlparse(ref_base)
        referer = (
            f"{ref_parsed.scheme}://{ref_parsed.netloc}/"
            if ref_parsed.scheme in ("http", "https") and ref_parsed.netloc
            else "https://hdrezka.ag/"
        )
        headers = {"Referer": referer, "User-Agent": "BeaconMedia/1.0"}
        subtitles = list(res.get("subtitles") or [])

        ext_updates: dict[str, Any] = {}
        if winning_confidence >= MIN_PERSIST_CONFIDENCE:
            ext_updates = {
                "rezka_url": winning_url,
                "match_source": "hdrezka",
                "match_label": winning_label,
                "match_confidence": round(winning_confidence, 3),
            }

        raw_studio = str(res.get("studio") or "HDRezka")
        primary_audio = parse_audio_and_codecs(
            raw_studio,
            voices=[raw_studio],
            preferred=ctx.preferred_voiceovers,
            default_studio=raw_studio or "HDRezka",
        )
        all_candidates: list[tuple[int, str]] = list(res.get("all_candidates") or [])
        if not all_candidates and res.get("url"):
            all_candidates = [(int(res.get("height") or 720), str(res["url"]))]

        expires_mono = time.monotonic() + 900.0
        variants: list[StreamVariantDTO] = []
        seen_heights: set[int] = set()
        for height, stream_url in all_candidates:
            if not stream_url or height in seen_heights:
                continue
            seen_heights.add(height)
            container = (
                "mp4"
                if ".mp4" in stream_url.lower().split("?")[0] and ".m3u8" not in stream_url.lower()
                else "hls"
            )
            variants.append(
                StreamVariantDTO(
                    variant_id=make_variant_id(
                        "http",
                        ctx.source_id or "hdrezka",
                        f"rezka:{winning_url}:{res.get('chosen_tr_arg') or primary_audio.studio_key}:s{ctx.season_number}e{ctx.episode_number}:{height}p",
                    ),
                    transport="http",
                    source_id=ctx.source_id or "online_extractors",
                    source_name="HDRezka",
                    provider_key=self.provider_key,
                    studio_key=primary_audio.studio_key,
                    studio_name=primary_audio.studio_name,
                    audio_type=primary_audio.audio_type,
                    language=primary_audio.language,
                    resolution_height=height,
                    quality_label=quality_label_for_height(height),
                    video_codecs=primary_audio.video_codecs,
                    container=container,
                    stream_url=stream_url,
                    headers=dict(headers),
                    raw_title=f"{winning_label} {height}p {primary_audio.studio_name}",
                    use_proxy=False,
                    subtitles=list(subtitles),
                    url_expires_mono=expires_mono,
                    external_id_updates=dict(ext_updates),
                    score=round(winning_confidence * 90.0, 2),
                )
            )

        # Emit lazy variants for all other translators on the same HDRezka page
        # (resolved on demand when the user switches audio track to avoid N HTTP hits upfront).
        chosen_tr_arg = res.get("chosen_tr_arg")
        chosen_tr_key = str(chosen_tr_arg) if chosen_tr_arg is not None else ""
        chosen_studio_norm = primary_audio.studio_name.strip().lower()
        hint_height = max(seen_heights) if seen_heights else int(res.get("height") or 1080)
        seen_lazy_keys: set[str] = set()
        for tr_name, tr_arg in res.get("translators") or []:
            tr_arg_str = str(tr_arg) if tr_arg is not None else ""
            if chosen_tr_key and tr_arg_str == chosen_tr_key:
                continue
            parsed_tr = parse_audio_and_codecs(
                str(tr_name),
                voices=[str(tr_name)],
                default_studio=str(tr_name) or "HDRezka",
            )
            tr_norm = parsed_tr.studio_name.strip().lower()
            if tr_norm == chosen_studio_norm and not chosen_tr_key:
                continue
            dedup_key = f"{tr_arg_str or tr_norm}"
            if dedup_key in seen_lazy_keys:
                continue
            seen_lazy_keys.add(dedup_key)
            variants.append(
                StreamVariantDTO(
                    variant_id=make_variant_id(
                        "http",
                        ctx.source_id or "hdrezka",
                        f"rezka_lazy:{winning_url}:{tr_arg_str or tr_norm}:s{ctx.season_number}e{ctx.episode_number}",
                    ),
                    transport="http",
                    source_id=ctx.source_id or "online_extractors",
                    source_name="HDRezka",
                    provider_key=self.provider_key,
                    studio_key=parsed_tr.studio_key,
                    studio_name=parsed_tr.studio_name,
                    audio_type=parsed_tr.audio_type,
                    language=parsed_tr.language,
                    resolution_height=hint_height,
                    quality_label=quality_label_for_height(hint_height),
                    video_codecs=parsed_tr.video_codecs,
                    container="hls",
                    stream_url=None,
                    headers=dict(headers),
                    raw_title=f"{winning_label} {parsed_tr.studio_name}",
                    use_proxy=False,
                    subtitles=list(subtitles),
                    lazy_resolve={
                        "provider": "hdrezka",
                        "rezka_url": winning_url,
                        "translator_id": tr_arg_str,
                        "translator_name": str(tr_name),
                        "referer": referer,
                    },
                    external_id_updates=dict(ext_updates),
                    score=round(winning_confidence * 85.0, 2),
                )
            )
        return variants

    async def resolve_hdrezka_lazy_variant(
        self,
        ctx: PlaybackContextDTO,
        lazy_resolve: dict[str, Any],
    ) -> list[StreamVariantDTO]:
        """Materialize a specific HDRezka translator on demand when a user switches audio."""
        mod = self._get_hdrezka()
        if mod is None:
            return []
        rezka_cls, _search_cls = self._resolve_hdrezka_classes(mod)
        if rezka_cls is None:
            return []

        target_url = str(lazy_resolve.get("rezka_url") or "").strip()
        tr_name = str(lazy_resolve.get("translator_name") or "").strip()
        referer = str(lazy_resolve.get("referer") or "https://hdrezka.ag/").strip()
        if not target_url:
            return []

        tr_ctx = PlaybackContextDTO(
            title_id=ctx.title_id,
            episode_id=ctx.episode_id,
            title=ctx.title,
            original_title=ctx.original_title,
            romaji_title=ctx.romaji_title,
            year=ctx.year,
            content_type=ctx.content_type,
            content_kind=ctx.content_kind,
            season_number=ctx.season_number,
            episode_number=ctx.episode_number,
            external_episode_id=ctx.external_episode_id,
            external_ids=ctx.external_ids,
            max_height=ctx.max_height,
            preferred_voiceovers=[tr_name] if tr_name else list(ctx.preferred_voiceovers),
            source_id=ctx.source_id,
            source_base_url=ctx.source_base_url,
            source_config=ctx.source_config,
        )

        def _extract_tr_sync() -> dict[str, Any]:
            api_obj = rezka_cls(target_url)
            return self._extract_hdrezka_stream_sync(api_obj, target_url, tr_ctx)

        try:
            res = await _call_nonblocking_bounded(_extract_tr_sync, timeout_sec=SYNC_EXTRACTOR_TIMEOUT_SEC)
        except (AttributeError, StreamNotFoundError) as exc:
            logger.warning("Lazy HDRezka translator '%s' DOM parse failed: %s", tr_name, exc)
            return []
        except Exception as exc:
            logger.warning("Lazy HDRezka translator '%s' resolve failed: %s", tr_name, exc)
            return []

        raw_studio = str(res.get("studio") or tr_name or "HDRezka")
        parsed_audio = parse_audio_and_codecs(
            raw_studio,
            voices=[raw_studio],
            default_studio=raw_studio,
        )
        headers = {"Referer": referer, "User-Agent": "BeaconMedia/1.0"}
        subtitles = list(res.get("subtitles") or [])
        expires_mono = time.monotonic() + 900.0
        out: list[StreamVariantDTO] = []
        for height, stream_url in res.get("all_candidates") or []:
            if not stream_url:
                continue
            container = (
                "mp4"
                if ".mp4" in stream_url.lower().split("?")[0] and ".m3u8" not in stream_url.lower()
                else "hls"
            )
            out.append(
                StreamVariantDTO(
                    variant_id=make_variant_id(
                        "http",
                        ctx.source_id or "hdrezka",
                        f"rezka:{target_url}:{res.get('chosen_tr_arg') or tr_name or parsed_audio.studio_key}:s{ctx.season_number}e{ctx.episode_number}:{height}p",
                    ),
                    transport="http",
                    source_id=ctx.source_id or "online_extractors",
                    source_name="HDRezka",
                    provider_key=self.provider_key,
                    studio_key=parsed_audio.studio_key,
                    studio_name=parsed_audio.studio_name,
                    audio_type=parsed_audio.audio_type,
                    language=parsed_audio.language,
                    resolution_height=height,
                    quality_label=quality_label_for_height(height),
                    video_codecs=parsed_audio.video_codecs,
                    container=container,
                    stream_url=stream_url,
                    headers=dict(headers),
                    raw_title=f"{ctx.title} {height}p {parsed_audio.studio_name}",
                    use_proxy=False,
                    subtitles=list(subtitles),
                    url_expires_mono=expires_mono,
                    score=90.0,
                )
            )
        return out

    async def collect_variants(self, ctx: PlaybackContextDTO) -> list[StreamVariantDTO]:
        """Collect ALL available variants (AniLiberty qualities + HDRezka primary & lazy translators)."""
        cfg = ctx.source_config or {}
        enable_al = bool(cfg.get("enable_aniliberty", True))
        enable_rezka = bool(cfg.get("enable_rezka", True))
        api_bases = self._get_aniliberty_bases(ctx.source_base_url, cfg)
        rezka_mirrors = self._get_rezka_mirrors(ctx.source_base_url, cfg)
        has_saved_rezka = bool(ctx.external_ids and ctx.external_ids.rezka_url)

        is_anime = (
            ctx.content_kind in ("ANIME", "DONGHUA")
            or bool(ctx.external_ids and (ctx.external_ids.aniliberty_alias or ctx.external_ids.shikimori_id))
        )

        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        try:
            tasks: list[Any] = []
            if is_anime and enable_al:
                tasks.append(self._collect_aniliberty_variants(client, ctx, api_bases))
            if enable_rezka and (rezka_mirrors or has_saved_rezka):
                tasks.append(self._collect_hdrezka_variants(client, ctx, rezka_mirrors))
            if not tasks:
                return []

            results = await asyncio.gather(*tasks, return_exceptions=True)
            merged: list[StreamVariantDTO] = []
            seen_ids: set[str] = set()
            for res in results:
                if isinstance(res, Exception):
                    logger.debug("OnlineExtractorsProvider.collect_variants subtask error: %s", res)
                    continue
                for v in res:
                    if v.variant_id not in seen_ids:
                        seen_ids.add(v.variant_id)
                        merged.append(v)
            return merged
        finally:
            if owns:
                await client.aclose()

    async def test_connection(
        self,
        base_url: str | None = None,
        config: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = config or {}
        caps = self.capabilities_status()
        al_bases = self._get_aniliberty_bases(base_url, cfg)
        rezka_mirrors = self._get_rezka_mirrors(base_url, cfg)
        client = self._require_http_client(cfg)
        owns = self._owns_http_client(client)
        al_ok = False
        al_status = "err"
        al_ping_ms: int | None = None
        al_used_mirror = al_bases[0]
        rezka_ok = False
        rezka_status = "не задано"
        rezka_ping_ms: int | None = None
        rezka_used_mirror: str | None = rezka_mirrors[0] if rezka_mirrors else None
        try:
            t0 = time.perf_counter()
            resp, al_used_mirror, al_exc = await self._aniliberty_get_with_failover(
                client,
                al_bases,
                "/app/search/releases",
                params={"query": "frieren"},
                headers={"User-Agent": "BeaconMedia/1.0"},
                timeout=5.0,
            )
            al_ping_ms = int(round((time.perf_counter() - t0) * 1000))
            if resp is not None:
                al_ok = resp.status_code < 400
                al_status = f"HTTP {resp.status_code}"
            else:
                al_status = str(al_exc or "timeout")

            for m_url in rezka_mirrors:
                rezka_used_mirror = m_url
                t1 = time.perf_counter()
                try:
                    r_resp = await client.get(
                        m_url,
                        headers={"User-Agent": "Mozilla/5.0 BeaconMedia/1.0"},
                        timeout=4.0,
                    )
                    rezka_ping_ms = int(round((time.perf_counter() - t1) * 1000))
                    rezka_status = f"HTTP {r_resp.status_code}"
                    if r_resp.status_code < 400:
                        rezka_ok = True
                        break
                    if r_resp.status_code not in FAILOVER_HTTP_STATUSES:
                        break
                except Exception as exc:
                    rezka_ping_ms = int(round((time.perf_counter() - t1) * 1000))
                    rezka_status = str(exc)
        finally:
            if owns:
                await client.aclose()

        best_ping = min(
            [p for p in (al_ping_ms if al_ok else None, rezka_ping_ms if rezka_ok else None) if p is not None],
            default=al_ping_ms or rezka_ping_ms,
        )
        return {
            "ok": al_ok or rezka_ok,
            "ping_ms": best_ping,
            "capabilities": caps,
            "extractors": {
                "aniliberty": {
                    "ok": al_ok,
                    "ping_ms": al_ping_ms,
                    "status": al_status,
                    "mirror": al_used_mirror,
                },
                "hdrezka": {
                    "ok": rezka_ok,
                    "ping_ms": rezka_ping_ms,
                    "status": rezka_status,
                    "mirror": rezka_used_mirror,
                    "installed": caps["hdrezka_api"],
                },
                "anime_dl_core": {
                    "ok": caps["anime_dl_core"],
                    "status": "установлен" if caps["anime_dl_core"] else "не уст.",
                },
            },
            "message": (
                f"AniLiberty: {al_status} ({al_ping_ms} мс) | HDRezka: {rezka_status}"
                + (f" ({rezka_ping_ms} мс)" if rezka_ping_ms is not None else "")
                + f" | anime-dl-core: {'да' if caps['anime_dl_core'] else 'не уст.'}"
                + f" | HdRezkaApi: {'да' if caps['hdrezka_api'] else 'не уст.'}"
            ),
        }
