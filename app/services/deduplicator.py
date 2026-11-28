"""Unified Entity Resolution & Title Deduplication Service (TitleDeduplicator).

Resolves canonical titles across all catalog/stream providers in priority order:
1. External IDs in title_external_ids:
   imdb_id -> mal_id / shikimori_id / anilist_id (and thetvdb_id / tvmaze_id)
   -> tmdb_id + kind/type -> kp_id -> aniliberty_alias / rezka_url
2. Exact (source_id, external_id)
3. Normalized title (RU/original/romaji) + year (±1) + content type

Also provides safe batch deduplication of existing SQLite rows without losing
user watch progress, watchlists, title preferences, episodes, or external IDs.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from app.core.time_utils import now_iso
from app.db.connection import Database
from app.providers.base import MediaTitleDTO

logger = logging.getLogger("beacon.deduplicator")

_NORM_RE = re.compile(r"[^a-zа-я0-9]+", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")


def normalize_dedup_title(text: str | None) -> str:
    """Normalize Russian/Latin titles aggressively for entity resolution matching."""
    if not text:
        return ""
    cleaned = str(text).casefold().replace("ё", "е")
    return _NORM_RE.sub("", cleaned)


def _titles_norm_set(*names: str | None) -> set[str]:
    out: set[str] = set()
    for n in names:
        norm = normalize_dedup_title(n)
        if len(norm) >= 3:
            out.add(norm)
    return out


def _compatible_kind(kind_a: str | None, kind_b: str | None) -> bool:
    """Prevent merging e.g. a live-action Western movie with an unrelated anime unless exact ID matched."""
    a = str(kind_a or "").upper()
    b = str(kind_b or "").upper()
    if not a or not b or a == b:
        return True
    anime_group = {"ANIME", "DONGHUA"}
    if (a in anime_group) != (b in anime_group):
        return False
    return True


def _tmdb_media_for_type(content_type: str | None, tmdb_media_type: str | None = None) -> str:
    if tmdb_media_type in ("movie", "tv"):
        return str(tmdb_media_type)
    return "movie" if str(content_type or "").upper() == "MOVIE" else "tv"


class TitleDeduplicator:
    """Canonical entity resolver and duplicate merger for Beacon Media SQLite library."""

    @staticmethod
    async def find_canonical_title_id(
        db: Database,
        t: MediaTitleDTO,
        source_id: str,
    ) -> tuple[str, bool, str | None]:
        """Find existing canonical title_id for incoming DTO.

        Returns (title_id, matched_existing, match_reason).
        """
        ext = t.external_ids or {}

        # 1. imdb_id (highest global cross-provider authority)
        imdb_val = str(ext.get("imdb_id") or "").strip()
        if imdb_val:
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE lower(imdb_id) = lower(?) LIMIT 1",
                (imdb_val,),
            )
            if row is not None:
                return str(row["title_id"]), True, "imdb_id"

        # 2. mal_id / shikimori_id / anilist_id (and thetvdb_id / tvmaze_id)
        if ext.get("mal_id") is not None and str(ext["mal_id"]).isdigit():
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE mal_id = ? LIMIT 1",
                (int(ext["mal_id"]),),
            )
            if row is not None:
                return str(row["title_id"]), True, "mal_id"

        shiki_val = str(ext.get("shikimori_id") or "").strip()
        if shiki_val:
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE shikimori_id = ? LIMIT 1",
                (shiki_val,),
            )
            if row is not None:
                return str(row["title_id"]), True, "shikimori_id"

        if ext.get("anilist_id") is not None and str(ext["anilist_id"]).isdigit():
            try:
                row = await db.fetchone(
                    "SELECT title_id FROM title_external_ids WHERE anilist_id = ? LIMIT 1",
                    (int(ext["anilist_id"]),),
                )
                if row is not None:
                    return str(row["title_id"]), True, "anilist_id"
            except Exception:
                pass

        if ext.get("thetvdb_id") is not None and str(ext["thetvdb_id"]).isdigit():
            try:
                row = await db.fetchone(
                    "SELECT title_id FROM title_external_ids WHERE thetvdb_id = ? LIMIT 1",
                    (int(ext["thetvdb_id"]),),
                )
                if row is not None:
                    return str(row["title_id"]), True, "thetvdb_id"
            except Exception:
                pass

        if ext.get("tvmaze_id") is not None and str(ext["tvmaze_id"]).isdigit():
            try:
                row = await db.fetchone(
                    "SELECT title_id FROM title_external_ids WHERE tvmaze_id = ? LIMIT 1",
                    (int(ext["tvmaze_id"]),),
                )
                if row is not None:
                    return str(row["title_id"]), True, "tvmaze_id"
            except Exception:
                pass

        # 3. tmdb_id + kind/type (TMDB movie and TV namespaces overlap numerically!)
        if ext.get("tmdb_id") is not None and str(ext["tmdb_id"]).isdigit():
            media_type = _tmdb_media_for_type(t.type, ext.get("tmdb_media_type"))
            row = await db.fetchone(
                """
                SELECT e.title_id, t.type, t.content_kind
                FROM title_external_ids e
                JOIN titles t ON t.title_id = e.title_id
                WHERE e.tmdb_id = ?
                  AND (e.tmdb_media_type = ? OR (e.tmdb_media_type IS NULL AND t.type = ?))
                LIMIT 1
                """,
                (int(ext["tmdb_id"]), media_type, t.type),
            )
            if row is not None:
                return str(row["title_id"]), True, "tmdb_id"

        # 4. kp_id
        if ext.get("kp_id") is not None and str(ext["kp_id"]).isdigit():
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE kp_id = ? LIMIT 1",
                (int(ext["kp_id"]),),
            )
            if row is not None:
                return str(row["title_id"]), True, "kp_id"

        # 5. Extractor bindings
        if ext.get("aniliberty_alias"):
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE aniliberty_alias = ? LIMIT 1",
                (str(ext["aniliberty_alias"]).strip(),),
            )
            if row is not None:
                return str(row["title_id"]), True, "aniliberty_alias"

        if ext.get("rezka_url"):
            row = await db.fetchone(
                "SELECT title_id FROM title_external_ids WHERE rezka_url = ? LIMIT 1",
                (str(ext["rezka_url"]).strip(),),
            )
            if row is not None:
                return str(row["title_id"]), True, "rezka_url"

        # 6. Same source + external_id
        row = await db.fetchone(
            "SELECT title_id FROM titles WHERE source_id = ? AND external_id = ? LIMIT 1",
            (source_id, t.external_id),
        )
        if row is not None:
            return str(row["title_id"]), True, "source_external_id"

        # 7. Normalized title + year (±1) + content type + compatible kind
        if t.year and int(t.year) > 1900:
            cand_norms = _titles_norm_set(t.title, t.original_title, t.romaji_title)
            if cand_norms:
                yr = int(t.year)
                nearby_rows = await db.fetchall(
                    """
                    SELECT title_id, title, original_title, romaji_title, content_kind, year
                    FROM titles
                    WHERE type = ? AND year BETWEEN ? AND ?
                    LIMIT 250
                    """,
                    (t.type, yr - 1, yr + 1),
                )
                for sr in nearby_rows:
                    if not _compatible_kind(t.content_kind, sr["content_kind"]):
                        continue
                    sr_norms = _titles_norm_set(
                        sr["title"], sr["original_title"], sr["romaji_title"]
                    )
                    if cand_norms & sr_norms:
                        return str(sr["title_id"]), True, "normalized_title_year"

        return t.title_id, False, None

    @staticmethod
    async def source_catalog_priority(db: Database, source_id: str | None) -> int:
        if not source_id:
            return 999
        row = await db.fetchone(
            "SELECT COALESCE(catalog_priority, priority, 500) AS p FROM sources WHERE source_id = ?",
            (source_id,),
        )
        return int(row["p"]) if row and row["p"] is not None else 500

    @staticmethod
    async def should_incoming_override_metadata(
        db: Database,
        existing_title_id: str,
        incoming_source_id: str,
    ) -> bool:
        """Return True if incoming source has equal or higher catalog priority than existing title's source."""
        row = await db.fetchone(
            """
            SELECT COALESCE(s.catalog_priority, s.priority, 500) AS existing_prio
            FROM titles t
            LEFT JOIN sources s ON s.source_id = t.source_id
            WHERE t.title_id = ?
            """,
            (existing_title_id,),
        )
        if row is None:
            return True
        existing_prio = int(row["existing_prio"] if row["existing_prio"] is not None else 500)
        incoming_prio = await TitleDeduplicator.source_catalog_priority(db, incoming_source_id)
        return incoming_prio <= existing_prio

    @staticmethod
    async def _merge_two_titles(
        db: Database,
        canonical_id: str,
        duplicate_id: str,
    ) -> dict[str, int]:
        """Merge duplicate_id into canonical_id preserving all external IDs, episodes, progress & states."""
        if canonical_id == duplicate_id:
            return {"episodes_relinked": 0, "external_ids_merged": 0}

        now = now_iso()
        canon = await db.fetchone("SELECT * FROM titles WHERE title_id = ?", (canonical_id,))
        dup = await db.fetchone("SELECT * FROM titles WHERE title_id = ?", (duplicate_id,))
        if canon is None or dup is None:
            return {"episodes_relinked": 0, "external_ids_merged": 0}

        # 1. Fill missing metadata on canonical card from duplicate
        def _pick_str(c_val: Any, d_val: Any) -> str | None:
            cs = str(c_val or "").strip()
            ds = str(d_val or "").strip()
            return cs if cs else (ds if ds else None)

        new_desc = str(canon["short_description"] or "")
        dup_desc = str(dup["short_description"] or "")
        if len(dup_desc.strip()) > len(new_desc.strip()) and len(new_desc.strip()) < 40:
            new_desc = dup_desc

        new_rating = float(canon["rating"] or 0.0)
        if new_rating <= 0.0 and float(dup["rating"] or 0.0) > 0.0:
            new_rating = float(dup["rating"])

        new_playable = str(canon["playable_status"] or "unknown")
        dup_playable = str(dup["playable_status"] or "unknown")
        if dup_playable == "verified":
            new_playable = "verified"
        elif new_playable == "unknown" and dup_playable != "unknown":
            new_playable = dup_playable

        await db.execute(
            """
            UPDATE titles
            SET original_title = COALESCE(?, original_title),
                romaji_title = COALESCE(?, romaji_title),
                short_description = ?,
                short_tagline = COALESCE(?, short_tagline),
                rating = ?,
                seasons_count = MAX(seasons_count, ?),
                vote_count = MAX(vote_count, ?),
                popularity = MAX(popularity, ?),
                poster_url = COALESCE(poster_url, ?),
                backdrop_url = COALESCE(backdrop_url, ?),
                poster_source_url = COALESCE(poster_source_url, ?),
                backdrop_source_url = COALESCE(backdrop_source_url, ?),
                original_language = COALESCE(original_language, ?),
                release_date = COALESCE(release_date, ?),
                playable_status = ?,
                updated_at = ?
            WHERE title_id = ?
            """,
            (
                _pick_str(canon["original_title"], dup["original_title"]),
                _pick_str(canon["romaji_title"], dup["romaji_title"]),
                new_desc,
                _pick_str(canon["short_tagline"], dup["short_tagline"]),
                new_rating,
                int(dup["seasons_count"] or 0),
                int(dup["vote_count"] or 0),
                float(dup["popularity"] or 0.0),
                dup["poster_url"],
                dup["backdrop_url"],
                dup["poster_source_url"],
                dup["backdrop_source_url"],
                dup["original_language"],
                dup["release_date"],
                new_playable,
                now,
                canonical_id,
            ),
        )

        # 2. Merge title_external_ids onto canonical_id
        ext_merged = 0
        dup_ext = await db.fetchone(
            "SELECT * FROM title_external_ids WHERE title_id = ?", (duplicate_id,)
        )
        if dup_ext is not None:
            keys = set(dup_ext.keys())
            await db.execute(
                """
                INSERT INTO title_external_ids (
                    title_id, tmdb_id, tmdb_media_type, imdb_id, kp_id,
                    shikimori_id, mal_id, aniliberty_alias, rezka_url,
                    match_source, match_label, match_confidence,
                    anilist_id, thetvdb_id, tvmaze_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(title_id) DO UPDATE SET
                    tmdb_id = COALESCE(title_external_ids.tmdb_id, excluded.tmdb_id),
                    tmdb_media_type = COALESCE(title_external_ids.tmdb_media_type, excluded.tmdb_media_type),
                    imdb_id = COALESCE(title_external_ids.imdb_id, excluded.imdb_id),
                    kp_id = COALESCE(title_external_ids.kp_id, excluded.kp_id),
                    shikimori_id = COALESCE(title_external_ids.shikimori_id, excluded.shikimori_id),
                    mal_id = COALESCE(title_external_ids.mal_id, excluded.mal_id),
                    aniliberty_alias = COALESCE(title_external_ids.aniliberty_alias, excluded.aniliberty_alias),
                    rezka_url = COALESCE(title_external_ids.rezka_url, excluded.rezka_url),
                    match_source = COALESCE(title_external_ids.match_source, excluded.match_source),
                    match_label = COALESCE(title_external_ids.match_label, excluded.match_label),
                    match_confidence = COALESCE(title_external_ids.match_confidence, excluded.match_confidence),
                    anilist_id = COALESCE(title_external_ids.anilist_id, excluded.anilist_id),
                    thetvdb_id = COALESCE(title_external_ids.thetvdb_id, excluded.thetvdb_id),
                    tvmaze_id = COALESCE(title_external_ids.tvmaze_id, excluded.tvmaze_id),
                    updated_at = excluded.updated_at
                """,
                (
                    canonical_id,
                    dup_ext["tmdb_id"],
                    dup_ext["tmdb_media_type"],
                    dup_ext["imdb_id"],
                    dup_ext["kp_id"],
                    dup_ext["shikimori_id"],
                    dup_ext["mal_id"] if "mal_id" in keys else None,
                    dup_ext["aniliberty_alias"],
                    dup_ext["rezka_url"],
                    dup_ext["match_source"] if "match_source" in keys else None,
                    dup_ext["match_label"] if "match_label" in keys else None,
                    dup_ext["match_confidence"] if "match_confidence" in keys else None,
                    dup_ext["anilist_id"] if "anilist_id" in keys else None,
                    dup_ext["thetvdb_id"] if "thetvdb_id" in keys else None,
                    dup_ext["tvmaze_id"] if "tvmaze_id" in keys else None,
                    now,
                ),
            )
            ext_merged = 1

        # 3. Copy title_tags
        await db.execute(
            """
            INSERT OR IGNORE INTO title_tags (title_id, tag_type, tag_code)
            SELECT ?, tag_type, tag_code FROM title_tags WHERE title_id = ?
            """,
            (canonical_id, duplicate_id),
        )

        # 4. Copy non-conflicting episodes to canonical_id & map conflicting episodes for watch_progress
        #    (episodes PK is (title_id, episode_id) and watch_progress has composite FK (title_id, episode_id),
        #     so we INSERT copies under canonical_id and let DELETE FROM titles cascade the duplicate's rows)
        canon_eps = await db.fetchall(
            "SELECT episode_id, season_number, episode_number FROM episodes WHERE title_id = ?",
            (canonical_id,),
        )
        canon_se_map = {
            (int(r["season_number"]), int(r["episode_number"])): str(r["episode_id"])
            for r in canon_eps
        }
        canon_ep_ids = {str(r["episode_id"]) for r in canon_eps}
        dup_eps = await db.fetchall(
            """
            SELECT episode_id, season_number, episode_number, title, subtitle, duration_sec,
                   intro_start_sec, intro_end_sec, credits_start_sec, air_date,
                   external_episode_id, available_audio_json, created_at
            FROM episodes
            WHERE title_id = ?
            """,
            (duplicate_id,),
        )
        episodes_relinked = 0
        ep_remap: dict[str, str] = {}
        for de in dup_eps:
            se = (int(de["season_number"]), int(de["episode_number"]))
            de_id = str(de["episode_id"])
            if se in canon_se_map:
                ep_remap[de_id] = canon_se_map[se]
            else:
                target_ep_id = de_id
                if target_ep_id in canon_ep_ids:
                    target_ep_id = f"{de_id}_s{se[0]}e{se[1]}"
                await db.execute(
                    """
                    INSERT OR IGNORE INTO episodes (
                        title_id, episode_id, season_number, episode_number, title, subtitle,
                        duration_sec, intro_start_sec, intro_end_sec, credits_start_sec,
                        air_date, external_episode_id, available_audio_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        canonical_id,
                        target_ep_id,
                        int(de["season_number"]),
                        int(de["episode_number"]),
                        de["title"],
                        de["subtitle"],
                        int(de["duration_sec"] or 0),
                        de["intro_start_sec"],
                        de["intro_end_sec"],
                        de["credits_start_sec"],
                        de["air_date"],
                        de["external_episode_id"],
                        de["available_audio_json"] or "[]",
                        de["created_at"] or now,
                        now,
                    ),
                )
                canon_se_map[se] = target_ep_id
                canon_ep_ids.add(target_ep_id)
                ep_remap[de_id] = target_ep_id
                episodes_relinked += 1

        # 5. Re-parent watch_progress cleanly under composite PK (profile_id, title_id, episode_id)
        dup_prog = await db.fetchall(
            "SELECT * FROM watch_progress WHERE title_id = ?", (duplicate_id,)
        )
        for wp in dup_prog:
            target_ep = ep_remap.get(str(wp["episode_id"]), str(wp["episode_id"]))
            if target_ep not in canon_ep_ids:
                continue
            await db.execute(
                """
                INSERT INTO watch_progress (
                    profile_id, title_id, episode_id, season_number, episode_number,
                    position_sec, duration_sec, is_completed, is_rewatch,
                    source, updated_at, server_received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(profile_id, title_id, episode_id) DO UPDATE SET
                    position_sec = MAX(watch_progress.position_sec, excluded.position_sec),
                    duration_sec = MAX(watch_progress.duration_sec, excluded.duration_sec),
                    is_completed = MAX(watch_progress.is_completed, excluded.is_completed),
                    updated_at = excluded.updated_at,
                    server_received_at = excluded.server_received_at
                """,
                (
                    wp["profile_id"],
                    canonical_id,
                    target_ep,
                    int(wp["season_number"] or 0),
                    int(wp["episode_number"] or 0),
                    int(wp["position_sec"] or 0),
                    int(wp["duration_sec"] or 0),
                    int(wp["is_completed"] or 0),
                    int(wp["is_rewatch"] or 0),
                    str(wp["source"] or "WEB_CLIENT"),
                    now,
                    str(wp["server_received_at"] or now),
                ),
            )

        # 6. Merge profile_title_state (keep WATCHING/COMPLETED/list status if canonical is NONE)
        dup_states = await db.fetchall(
            "SELECT * FROM profile_title_state WHERE title_id = ?", (duplicate_id,)
        )
        for st in dup_states:
            existing_st = await db.fetchone(
                "SELECT * FROM profile_title_state WHERE profile_id = ? AND title_id = ?",
                (st["profile_id"], canonical_id),
            )
            if existing_st is None:
                await db.execute(
                    "UPDATE profile_title_state SET title_id = ?, updated_at = ? WHERE profile_id = ? AND title_id = ?",
                    (canonical_id, now, st["profile_id"], duplicate_id),
                )
            else:
                # Preserve non-NONE web_list_status or user_rating
                if str(existing_st["web_list_status"] or "NONE") == "NONE" and str(st["web_list_status"] or "NONE") != "NONE":
                    await db.execute(
                        "UPDATE profile_title_state SET web_list_status = ?, updated_at = ? WHERE profile_id = ? AND title_id = ?",
                        (st["web_list_status"], now, st["profile_id"], canonical_id),
                    )
                if existing_st["user_rating"] is None and st["user_rating"] is not None:
                    await db.execute(
                        "UPDATE profile_title_state SET user_rating = ?, updated_at = ? WHERE profile_id = ? AND title_id = ?",
                        (st["user_rating"], now, st["profile_id"], canonical_id),
                    )

        # 7. Preserve profile_title_prefs where missing on canonical
        try:
            await db.execute(
                """
                INSERT OR IGNORE INTO profile_title_prefs (
                    profile_id, title_id, studio_name, audio_type, max_height, updated_at
                )
                SELECT profile_id, ?, studio_name, audio_type, max_height, updated_at
                FROM profile_title_prefs
                WHERE title_id = ?
                """,
                (canonical_id, duplicate_id),
            )
        except Exception:
            pass

        # 8. Delete duplicate row (cascades remaining child rows cleanly)
        await db.execute("DELETE FROM stream_cache WHERE title_id = ?", (duplicate_id,))
        await db.execute("DELETE FROM titles WHERE title_id = ?", (duplicate_id,))

        return {
            "episodes_relinked": episodes_relinked,
            "external_ids_merged": ext_merged,
        }

    @staticmethod
    async def deduplicate_database(
        db: Database,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Scan all titles in SQLite, cluster duplicates by IDs and normalized title+year(±1)+type, and merge."""
        rows = await db.fetchall(
            """
            SELECT t.title_id, t.type, t.content_kind, t.title, t.original_title, t.romaji_title,
                   t.year, t.poster_source_url, t.short_description, t.playable_status,
                   t.source_id, t.created_at,
                   COALESCE(s.catalog_priority, s.priority, 500) AS source_priority,
                   e.imdb_id, e.mal_id, e.shikimori_id, e.tmdb_id, e.tmdb_media_type, e.kp_id,
                   e.anilist_id, e.thetvdb_id, e.tvmaze_id
            FROM titles t
            LEFT JOIN sources s ON s.source_id = t.source_id
            LEFT JOIN title_external_ids e ON e.title_id = t.title_id
            ORDER BY t.created_at ASC, t.title_id ASC
            """
        )
        items = [dict(r) for r in rows]
        n = len(items)
        if n <= 1:
            return {
                "dry_run": dry_run,
                "scanned_titles": n,
                "duplicate_groups": 0,
                "merged_titles": 0,
                "episodes_relinked": 0,
                "external_ids_merged": 0,
                "groups": [],
            }

        parent = list(range(n))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        # Pass 1: External ID buckets
        id_buckets: dict[tuple[str, str], int] = {}
        for idx, it in enumerate(items):
            keys_to_index: list[tuple[str, str]] = []
            if it.get("imdb_id"):
                keys_to_index.append(("imdb", str(it["imdb_id"]).strip().lower()))
            if it.get("mal_id") is not None:
                keys_to_index.append(("mal", str(it["mal_id"])))
            if it.get("shikimori_id"):
                keys_to_index.append(("shiki", str(it["shikimori_id"]).strip()))
            if it.get("anilist_id") is not None:
                keys_to_index.append(("anilist", str(it["anilist_id"])))
            if it.get("thetvdb_id") is not None:
                keys_to_index.append(("thetvdb", str(it["thetvdb_id"])))
            if it.get("tvmaze_id") is not None:
                keys_to_index.append(("tvmaze", str(it["tvmaze_id"])))
            if it.get("tmdb_id") is not None:
                mt = _tmdb_media_for_type(it.get("type"), it.get("tmdb_media_type"))
                keys_to_index.append(("tmdb", f"{mt}:{it['tmdb_id']}"))
            if it.get("kp_id") is not None:
                keys_to_index.append(("kp", str(it["kp_id"])))

            for bk in keys_to_index:
                prev = id_buckets.get(bk)
                if prev is not None:
                    union(prev, idx)
                else:
                    id_buckets[bk] = idx

        # Pass 2: Normalized title + year (±1) + type + compatible kind
        norm_index: dict[tuple[str, str], list[int]] = {}
        for idx, it in enumerate(items):
            yr = int(it.get("year") or 0)
            if yr <= 1900:
                continue
            ctype = str(it.get("type") or "MOVIE")
            for norm_name in _titles_norm_set(it.get("title"), it.get("original_title"), it.get("romaji_title")):
                bucket = norm_index.setdefault((ctype, norm_name), [])
                for other_idx in bucket:
                    other = items[other_idx]
                    if abs(yr - int(other.get("year") or 0)) <= 1 and _compatible_kind(
                        it.get("content_kind"), other.get("content_kind")
                    ):
                        union(other_idx, idx)
                bucket.append(idx)

        # Group clusters
        clusters: dict[int, list[int]] = {}
        for idx in range(n):
            clusters.setdefault(find(idx), []).append(idx)

        dup_clusters = [members for members in clusters.values() if len(members) > 1]

        def _rank_canonical(idx: int) -> tuple[int, int, int, int, str]:
            it = items[idx]
            prio = int(it.get("source_priority") or 500)
            is_verified = 0 if str(it.get("playable_status") or "") == "verified" else 1
            has_poster = 0 if it.get("poster_source_url") else 1
            desc_len = -len(str(it.get("short_description") or "").strip())
            return (prio, is_verified, has_poster, desc_len, str(it["title_id"]))

        merged_titles = 0
        episodes_relinked = 0
        external_ids_merged = 0
        group_summaries: list[dict[str, Any]] = []

        for members in dup_clusters:
            members_sorted = sorted(members, key=_rank_canonical)
            canon_item = items[members_sorted[0]]
            canon_id = str(canon_item["title_id"])
            dup_ids = [str(items[m]["title_id"]) for m in members_sorted[1:]]

            if not dry_run:
                for d_id in dup_ids:
                    res = await TitleDeduplicator._merge_two_titles(db, canon_id, d_id)
                    episodes_relinked += res["episodes_relinked"]
                    external_ids_merged += res["external_ids_merged"]
                    merged_titles += 1
            else:
                merged_titles += len(dup_ids)

            if len(group_summaries) < 25:
                group_summaries.append(
                    {
                        "canonical_title_id": canon_id,
                        "title": str(canon_item["title"]),
                        "year": int(canon_item["year"] or 0),
                        "merged_ids": dup_ids,
                    }
                )

        return {
            "dry_run": dry_run,
            "scanned_titles": n,
            "duplicate_groups": len(dup_clusters),
            "merged_titles": merged_titles,
            "episodes_relinked": episodes_relinked,
            "external_ids_merged": external_ids_merged,
            "groups": group_summaries,
        }
