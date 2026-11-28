"""Explainable SQLite + Python recommendation engine with O(1) exponential time decay."""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta
from typing import Any

from app.core.time_utils import parse_iso_utc, to_iso_utc, utc_now
from app.db.connection import Database
from app.schemas.tv_v1 import CatalogTab, CatalogToggle, HomeShelf, TitleCard


TOPIC_SHELF_META: dict[str, tuple[str, str]] = {
    "DETECTIVE_MYSTERY": ("shelf_cozy_detectives", "Детективы и расследования"),
    "FAMILY_STORIES": ("shelf_family_stories", "Душевные и семейные истории"),
    "LIGHT_COMEDY": ("shelf_warm_cinema", "Лёгкие комедии на вечер"),
    "DOCTORS_FATES": ("shelf_doctors_fates", "Про врачей и судьбы"),
    "HISTORY": ("shelf_history_eras", "История и эпохи"),
    "NATURE_TRAVEL": ("shelf_nature_travel", "Путешествия и природа"),
}

# Soft adjacent topics for 10–15% diversity injection so shelves avoid echo chambers
ADJACENT_TOPICS: dict[str, list[str]] = {
    "DETECTIVE_MYSTERY": ["HISTORY", "DOCTORS_FATES"],
    "FAMILY_STORIES": ["LIGHT_COMEDY", "DOCTORS_FATES"],
    "LIGHT_COMEDY": ["FAMILY_STORIES", "NATURE_TRAVEL"],
    "DOCTORS_FATES": ["FAMILY_STORIES", "DETECTIVE_MYSTERY"],
    "HISTORY": ["DETECTIVE_MYSTERY", "NATURE_TRAVEL"],
    "NATURE_TRAVEL": ["HISTORY", "LIGHT_COMEDY"],
}

CATALOG_TAB_TOPIC_MAP: dict[str, list[str]] = {
    "detectives": ["DETECTIVE_MYSTERY"],
    "warm_comedy": ["FAMILY_STORIES", "LIGHT_COMEDY"],
    "doctors": ["DOCTORS_FATES"],
    "history": ["HISTORY"],
    "nature": ["NATURE_TRAVEL"],
}


def encode_cursor(offset: int) -> str:
    payload = json.dumps({"offset": offset}).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii")


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
        data = json.loads(raw.decode("utf-8"))
        offset = int(data.get("offset", 0))
        return max(0, offset)
    except Exception:
        return 0


def decay_weight(
    weight: float,
    updated_at_iso: str | None,
    now: datetime,
    half_life_days: float = 35.0,
) -> float:
    """Exact exponential decay: w * 0.5 ** (age_days / half_life_days)."""
    if weight == 0.0:
        return 0.0
    prev = parse_iso_utc(updated_at_iso)
    if prev is None:
        return weight
    age_days = max(0.0, (now - prev).total_seconds() / 86400.0)
    if age_days == 0.0:
        return weight
    return weight * (0.5 ** (age_days / half_life_days))


async def get_decayed_weights(
    db: Database,
    profile_id: str,
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> dict[tuple[str, str], float]:
    ref_now = now or utc_now()
    rows = await db.fetchall(
        """
        SELECT tag_type, tag_code, weight, updated_at
        FROM profile_tag_weights
        WHERE profile_id = ?
        """,
        (profile_id,),
    )
    weights: dict[tuple[str, str], float] = {}
    for r in rows:
        decayed = decay_weight(
            float(r["weight"]), str(r["updated_at"]), ref_now, half_life_days
        )
        weights[(str(r["tag_type"]), str(r["tag_code"]))] = decayed
    return weights


async def apply_tag_weight_deltas(
    db: Database,
    profile_id: str,
    deltas: list[tuple[str, str, float]],
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> None:
    """Apply exact lazy exponential decay then add delta to each (tag_type, tag_code)."""
    ref_now = now or utc_now()
    now_str = to_iso_utc(ref_now)
    assert now_str is not None

    for tag_type, tag_code, delta in deltas:
        if tag_type == "STOP_FLAG" or delta == 0.0:
            continue
        row = await db.fetchone(
            """
            SELECT weight, updated_at
            FROM profile_tag_weights
            WHERE profile_id = ? AND tag_type = ? AND tag_code = ?
            """,
            (profile_id, tag_type, tag_code),
        )
        if row is not None:
            base = decay_weight(
                float(row["weight"]), str(row["updated_at"]), ref_now, half_life_days
            )
            new_weight = max(-25.0, min(50.0, base + delta))
            await db.execute(
                """
                UPDATE profile_tag_weights
                SET weight = ?, updated_at = ?
                WHERE profile_id = ? AND tag_type = ? AND tag_code = ?
                """,
                (new_weight, now_str, profile_id, tag_type, tag_code),
            )
        else:
            new_weight = max(-25.0, min(50.0, delta))
            await db.execute(
                """
                INSERT INTO profile_tag_weights (profile_id, tag_type, tag_code, weight, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (profile_id, tag_type, tag_code, new_weight, now_str),
            )


async def apply_title_event_delta(
    db: Database,
    profile_id: str,
    title_id: str,
    delta: float,
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> None:
    """Propagate a behavioral signal delta onto all non-stop tags of a title."""
    if delta == 0.0:
        return
    tag_rows = await db.fetchall(
        """
        SELECT tag_type, tag_code
        FROM title_tags
        WHERE title_id = ? AND tag_type != 'STOP_FLAG'
        """,
        (title_id,),
    )
    deltas: list[tuple[str, str, float]] = []
    for r in tag_rows:
        tag_type = str(r["tag_type"])
        tag_code = str(r["tag_code"])
        # Topics carry full delta; metadata tags (PACE, FORMAT, ORIGIN, ERA, PERSON) carry scaled delta
        scale = 1.0 if tag_type == "TOPIC" else 0.45
        deltas.append((tag_type, tag_code, delta * scale))
    await apply_tag_weight_deltas(db, profile_id, deltas, now=now, half_life_days=half_life_days)


def row_to_title_card(
    row: dict[str, Any],
    *,
    badge_type: str = "NONE",
    badge_text: str | None = None,
) -> TitleCard:
    t_type = str(row["type"])
    seasons = int(row["seasons_count"]) if t_type == "SERIES" else None
    return TitleCard(
        title_id=str(row["title_id"]),
        type=t_type,  # type: ignore[arg-type]
        title=str(row["title"]),
        year=int(row["year"]),
        duration_minutes=int(row["duration_minutes"]),
        seasons_count=seasons,
        poster_url=row["poster_url"] or None,
        short_tagline=str(row["short_tagline"]),
        badge_type=badge_type,
        badge_text=badge_text,
    )


async def get_profile_stop_filters(db: Database, profile_id: str) -> set[str]:
    rows = await db.fetchall(
        "SELECT filter_code FROM profile_stop_filters WHERE profile_id = ?",
        (profile_id,),
    )
    return {str(r["filter_code"]) for r in rows}


def get_allowed_kinds(profile: dict[str, Any]) -> set[str]:
    try:
        kinds = json.loads(str(profile.get("allowed_kinds_json") or '["MOVIE","SERIES"]'))
        if isinstance(kinds, list) and kinds:
            return {str(k) for k in kinds}
    except Exception:
        pass
    return {"MOVIE", "SERIES"}


async def _load_candidate_pool(
    db: Database,
    profile: dict[str, Any],
    *,
    exclude_watched_and_dropped: bool = True,
    exclude_in_progress: bool = False,
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> list[dict[str, Any]]:
    """Fetch profile-eligible titles, compute decayed taste scores, and sort."""
    ref_now = now or utc_now()
    profile_id = str(profile["profile_id"])
    allowed_kinds = get_allowed_kinds(profile)
    stop_filters = await get_profile_stop_filters(db, profile_id)
    weights = await get_decayed_weights(db, profile_id, ref_now, half_life_days)

    placeholders = ",".join("?" for _ in allowed_kinds)
    title_rows = await db.fetchall(
        f"SELECT * FROM titles WHERE content_kind IN ({placeholders})",
        tuple(allowed_kinds),
    )
    if not title_rows:
        return []

    tag_rows = await db.fetchall("SELECT title_id, tag_type, tag_code FROM title_tags")
    tags_by_title: dict[str, list[tuple[str, str]]] = {}
    stop_by_title: dict[str, set[str]] = {}
    for tr in tag_rows:
        tid = str(tr["title_id"])
        ttype = str(tr["tag_type"])
        tcode = str(tr["tag_code"])
        if ttype == "STOP_FLAG":
            stop_by_title.setdefault(tid, set()).add(tcode)
        else:
            tags_by_title.setdefault(tid, []).append((ttype, tcode))

    state_rows = await db.fetchall(
        "SELECT * FROM profile_title_state WHERE profile_id = ?",
        (profile_id,),
    )
    state_by_title = {str(sr["title_id"]): dict(sr) for sr in state_rows}

    excluded_states = {"WATCHED", "WAITING_NEW_SEASON", "DROPPED", "HIDDEN"}
    if exclude_in_progress:
        excluded_states.add("IN_PROGRESS")
        excluded_states.add("NEW_EPISODE_AVAILABLE")

    candidates: list[dict[str, Any]] = []
    for raw in title_rows:
        item = dict(raw)
        tid = str(item["title_id"])

        # Hard stop-filter exclusion
        title_stops = stop_by_title.get(tid, set())
        if stop_filters and (title_stops & stop_filters):
            continue

        st = state_by_title.get(tid)
        if exclude_watched_and_dropped and st is not None:
            if str(st["watch_state"]) in excluded_states:
                continue

        # Compute explainable taste score
        title_tags = tags_by_title.get(tid, [])
        tag_score = 0.0
        topics: set[str] = set()
        for ttype, tcode in title_tags:
            if ttype == "TOPIC":
                topics.add(tcode)
            tag_score += weights.get((ttype, tcode), 0.0)

        # Base quality prior from rating (0..1.5)
        score = tag_score + (float(item["rating"]) - 6.0) * 0.4

        # Boost WANT_TO_WATCH from calibration blitz
        if st is not None:
            score += float(st.get("want_to_watch_boost") or 0.0)
            dismissed_until = parse_iso_utc(st.get("dismissed_until"))
            if dismissed_until is not None and dismissed_until > ref_now:
                # 7-day soft decay penalty for CARD_OPENED_AND_DISMISSED
                remaining_ratio = (dismissed_until - ref_now).total_seconds() / (7 * 86400.0)
                score -= 4.5 * max(0.2, min(1.0, remaining_ratio))

        item["_score"] = score
        item["_topics"] = topics
        item["_tags"] = title_tags
        candidates.append(item)

    candidates.sort(key=lambda x: (-x["_score"], -float(x["rating"]), -int(x["year"]), x["title_id"]))
    return candidates


async def build_home_shelves(
    db: Database,
    profile: dict[str, Any],
    *,
    exclude_title_ids: set[str] | None = None,
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> list[HomeShelf]:
    """Build 2–3 dynamic shelves (5–7 cards each) tailored to profile taste + 10–15% diversity."""
    ref_now = now or utc_now()
    profile_id = str(profile["profile_id"])
    weights = await get_decayed_weights(db, profile_id, ref_now, half_life_days)
    candidates = await _load_candidate_pool(
        db,
        profile,
        exclude_watched_and_dropped=True,
        exclude_in_progress=True,
        now=ref_now,
        half_life_days=half_life_days,
    )
    skip_ids = set(exclude_title_ids or set())
    pool = [c for c in candidates if str(c["title_id"]) not in skip_ids]
    if not pool:
        return []

    shelves: list[HomeShelf] = []
    used_ids: set[str] = set()

    # Shelf 1: Always personal "Подобрано для вас" (5–7 items, with 1 diversity pick when >= 6 items)
    shelf1_items: list[dict[str, Any]] = []
    top_personal = pool[:6]
    shelf1_items.extend(top_personal)
    shelf1_ids = {str(x["title_id"]) for x in shelf1_items}

    # Inject 1 soft adjacent diversity item (~14% of 7 items) if available
    top_topics = sorted(
        [(code, w) for (ttype, code), w in weights.items() if ttype == "TOPIC"],
        key=lambda kv: -kv[1],
    )
    if len(shelf1_items) >= 5 and len(pool) > len(shelf1_items):
        primary_topic = top_topics[0][0] if top_topics else None
        adj_topics = set(ADJACENT_TOPICS.get(primary_topic or "", ["NATURE_TRAVEL", "LIGHT_COMEDY"]))
        diversity_pick = next(
            (
                c
                for c in pool[6:]
                if str(c["title_id"]) not in shelf1_ids and (c["_topics"] & adj_topics)
            ),
            None,
        )
        if diversity_pick is not None:
            shelf1_items.append(diversity_pick)
        elif len(shelf1_items) < 7:
            shelf1_items.append(pool[6])

    shelf1_items = shelf1_items[:7]
    used_ids.update(str(x["title_id"]) for x in shelf1_items)
    shelves.append(
        HomeShelf(
            shelf_id="shelf_for_evening",
            title="Подобрано для вас",
            items=[row_to_title_card(x) for x in shelf1_items],
        )
    )

    # Determine topic ranking for Shelves 2 & 3
    ranked_topics = [code for code, _w in top_topics if code in TOPIC_SHELF_META]
    for fallback_topic in (
        "DETECTIVE_MYSTERY",
        "FAMILY_STORIES",
        "LIGHT_COMEDY",
        "DOCTORS_FATES",
        "HISTORY",
        "NATURE_TRAVEL",
    ):
        if fallback_topic not in ranked_topics:
            ranked_topics.append(fallback_topic)

    # Shelves 2 & 3: Dynamic top topics (preferring unused items, allowing light reuse only if catalog small)
    for topic_code in ranked_topics:
        if len(shelves) >= 3:
            break
        shelf_id, shelf_title = TOPIC_SHELF_META[topic_code]
        topic_matches = [
            c for c in pool if topic_code in c["_topics"] and str(c["title_id"]) not in used_ids
        ]
        # Add adjacent topic items if fewer than 5 pure matches remain
        if len(topic_matches) < 5:
            adj = set(ADJACENT_TOPICS.get(topic_code, []))
            adj_matches = [
                c
                for c in pool
                if (c["_topics"] & adj)
                and str(c["title_id"]) not in used_ids
                and c not in topic_matches
            ]
            topic_matches.extend(adj_matches[: max(0, 5 - len(topic_matches))])

        # If catalog is tiny (e.g. demo seed after many watched), allow remaining topic matches
        if not topic_matches:
            topic_matches = [c for c in pool if topic_code in c["_topics"]][:5]
        if not topic_matches:
            continue

        chosen = topic_matches[:7]
        used_ids.update(str(x["title_id"]) for x in chosen)
        shelves.append(
            HomeShelf(
                shelf_id=shelf_id,
                title=shelf_title,
                items=[row_to_title_card(x) for x in chosen],
            )
        )

    return shelves


async def build_catalog_config(
    db: Database,
    profile: dict[str, Any],
    now: datetime | None = None,
    half_life_days: float = 35.0,
) -> tuple[str, list[CatalogTab], list[CatalogToggle]]:
    """Build 5–6 dynamic catalog tabs adapted to profile + 3 contract filter toggles."""
    profile_id = str(profile["profile_id"])
    ui_mode = str(profile["ui_mode"])
    cat_ver = int(profile.get("catalog_version") or 1)
    version = f"cat-cfg-{cat_ver}"

    weights = await get_decayed_weights(db, profile_id, now or utc_now(), half_life_days)
    topic_weights = {
        code: w for (ttype, code), w in weights.items() if ttype == "TOPIC"
    }

    if ui_mode == "web_full":
        tabs = [
            CatalogTab(tab_id="new", label="Новинки"),
            CatalogTab(tab_id="movies", label="Фильмы"),
            CatalogTab(tab_id="series", label="Сериалы"),
            CatalogTab(tab_id="anime", label="Аниме"),
            CatalogTab(tab_id="donghua", label="Донхуа"),
            CatalogTab(tab_id="dorama", label="Дорамы"),
        ]
    else:
        tabs = [
            CatalogTab(tab_id="new", label="Новинки"),
            CatalogTab(tab_id="series", label="Сериалы"),
            CatalogTab(tab_id="movies", label="Фильмы"),
        ]
        # Pick top 2–3 dynamic genre tabs by profile taste
        dynamic_candidates = [
            ("detectives", "Детективы и тайны", topic_weights.get("DETECTIVE_MYSTERY", 0.5)),
            (
                "warm_comedy",
                "Душевное и комедии",
                max(topic_weights.get("FAMILY_STORIES", 0.4), topic_weights.get("LIGHT_COMEDY", 0.4)),
            ),
            ("doctors", "Про врачей и судьбы", topic_weights.get("DOCTORS_FATES", 0.2)),
            ("history", "История и эпохи", topic_weights.get("HISTORY", 0.1)),
            ("nature", "Природа и путешествия", topic_weights.get("NATURE_TRAVEL", 0.0)),
        ]
        dynamic_candidates.sort(key=lambda item: -item[2])
        for tab_id, label, _score in dynamic_candidates[:3]:
            tabs.append(CatalogTab(tab_id=tab_id, label=label))

    toggles = [
        CatalogToggle(key="completed_only", label="Только завершённые", default_value=False),
        CatalogToggle(key="fresh", label="Свежие", default_value=False),
        CatalogToggle(key="high_rating", label="Высокий рейтинг", default_value=False),
    ]
    return version, tabs, toggles


async def query_catalog_items(
    db: Database,
    profile: dict[str, Any],
    *,
    tab_id: str,
    completed_only: bool = False,
    fresh: bool = False,
    high_rating: bool = False,
    cursor: str | None = None,
    limit: int = 24,
    half_life_days: float = 35.0,
) -> tuple[list[TitleCard], str | None, bool, int]:
    candidates = await _load_candidate_pool(
        db,
        profile,
        exclude_watched_and_dropped=False,
        now=utc_now(),
        half_life_days=half_life_days,
    )

    # Filter out explicitly DROPPED / HIDDEN from catalog browsing
    profile_id = str(profile["profile_id"])
    hidden_rows = await db.fetchall(
        """
        SELECT title_id FROM profile_title_state
        WHERE profile_id = ? AND watch_state IN ('DROPPED', 'HIDDEN')
        """,
        (profile_id,),
    )
    hidden_ids = {str(r["title_id"]) for r in hidden_rows}
    filtered = [c for c in candidates if str(c["title_id"]) not in hidden_ids]

    if tab_id == "movies":
        filtered = [c for c in filtered if c["type"] == "MOVIE"]
    elif tab_id == "series":
        filtered = [c for c in filtered if c["type"] == "SERIES" and c["content_kind"] == "SERIES"]
    elif tab_id == "anime":
        filtered = [c for c in filtered if c["content_kind"] == "ANIME"]
    elif tab_id == "donghua":
        filtered = [c for c in filtered if c["content_kind"] == "DONGHUA"]
    elif tab_id == "dorama":
        filtered = [c for c in filtered if c["content_kind"] == "DORAMA"]
    elif tab_id == "new":
        filtered.sort(key=lambda x: (-int(x["year"]), -x["_score"]))
    elif tab_id in CATALOG_TAB_TOPIC_MAP:
        needed = set(CATALOG_TAB_TOPIC_MAP[tab_id])
        filtered = [c for c in filtered if c["_topics"] & needed]

    if completed_only:
        filtered = [c for c in filtered if str(c["series_status"]) in ("COMPLETED", "RELEASED")]
    if fresh:
        filtered = [c for c in filtered if int(c["year"]) >= 2022]
    if high_rating:
        filtered = [c for c in filtered if float(c["rating"]) >= 8.0]

    total = len(filtered)
    offset = decode_cursor(cursor)
    page = filtered[offset : offset + limit]
    has_more = (offset + limit) < total
    next_cursor = encode_cursor(offset + limit) if has_more else None
    return [row_to_title_card(x) for x in page], next_cursor, has_more, total


async def search_titles(
    db: Database,
    profile: dict[str, Any],
    *,
    query: str,
    cursor: str | None = None,
    limit: int = 24,
) -> tuple[list[TitleCard], str | None, bool, int]:
    """Case-insensitive Cyrillic + Latin + Romaji search using pre-normalized search_text."""
    profile_id = str(profile["profile_id"])
    allowed_kinds = get_allowed_kinds(profile)
    stop_filters = await get_profile_stop_filters(db, profile_id)

    norm_q = query.strip().casefold()
    like_pattern = f"%{norm_q}%"
    placeholders = ",".join("?" for _ in allowed_kinds)

    rows = await db.fetchall(
        f"""
        SELECT *
        FROM titles
        WHERE content_kind IN ({placeholders})
          AND search_text LIKE ?
        ORDER BY rating DESC, year DESC, title_id ASC
        """,
        (*allowed_kinds, like_pattern),
    )

    # Filter stop-flags and hidden/dropped titles
    stop_rows = await db.fetchall(
        "SELECT title_id, tag_code FROM title_tags WHERE tag_type = 'STOP_FLAG'"
    )
    stops_by_title: dict[str, set[str]] = {}
    for sr in stop_rows:
        stops_by_title.setdefault(str(sr["title_id"]), set()).add(str(sr["tag_code"]))

    hidden_rows = await db.fetchall(
        """
        SELECT title_id FROM profile_title_state
        WHERE profile_id = ? AND watch_state IN ('DROPPED', 'HIDDEN')
        """,
        (profile_id,),
    )
    hidden_ids = {str(r["title_id"]) for r in hidden_rows}

    matched: list[dict[str, Any]] = []
    for raw in rows:
        item = dict(raw)
        tid = str(item["title_id"])
        if tid in hidden_ids:
            continue
        if stop_filters and (stops_by_title.get(tid, set()) & stop_filters):
            continue
        # Rank exact title prefix matches first
        title_cf = str(item["title"]).casefold()
        rank = 0 if title_cf.startswith(norm_q) else (1 if norm_q in title_cf else 2)
        item["_rank"] = rank
        matched.append(item)

    matched.sort(key=lambda x: (x["_rank"], -float(x["rating"]), -int(x["year"]), x["title_id"]))

    total = len(matched)
    offset = decode_cursor(cursor)
    page = matched[offset : offset + limit]
    has_more = (offset + limit) < total
    next_cursor = encode_cursor(offset + limit) if has_more else None
    return [row_to_title_card(x) for x in page], next_cursor, has_more, total
