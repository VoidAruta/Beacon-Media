"""Tests for onboarding, Outbox idempotency, clock skew, LWW, BAD_VOICEOVER, time decay, and survey decay."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.core.beacon_bridge import beacon_bridge
from app.core.time_utils import to_iso_utc, utc_now
from app.services.recommender import decay_weight, get_decayed_weights
from app.services.survey_policy import compute_survey_policy
from tests.conftest import register_tv_device


async def test_onboarding_quiz_and_idempotent_submit(client):
    _reg, headers = await register_tv_device(client)
    quiz_resp = await client.get("/api/v1/onboarding/quiz", headers=headers)
    assert quiz_resp.status_code == 200
    quiz = quiz_resp.json()
    assert quiz["quiz_version"] == "onb-v1"
    assert len(quiz["steps"]) == 5
    blitz = quiz["steps"][4]["blitz_items"]
    assert 8 <= len(blitz) <= 10

    submit_payload = {
        "submission_id": "sub_idempotent_001",
        "quiz_version": "onb-v1",
        "client_timestamp": "2026-11-26T18:35:00Z",
        "answers": {
            "format": ["MOVIES_EVENING", "SHORT_SERIES"],
            "pace": ["CALM"],
            "favorite_topics": ["DETECTIVE_MYSTERY", "DOCTORS_FATES"],
            "stop_filters": ["GORE_VIOLENCE", "HORROR_MYSTIC", "OLD_BW"],
            "origin": ["RUSSIAN", "WESTERN"],
            "era": ["MODERN", "CLASSIC"],
            "blitz": [
                {"title_id": "ttl_5501", "reaction": "LIKED_OR_WATCHED"},
                {"title_id": "ttl_3011", "reaction": "WANT_TO_WATCH"},
                {"title_id": "ttl_3030", "reaction": "NOT_FOR_ME"},
            ],
        },
    }
    r1 = await client.post("/api/v1/onboarding/submit", headers=headers, json=submit_payload)
    assert r1.status_code == 200
    snap1 = r1.json()["snapshot_version"]

    # Replay same submission_id -> idempotent, does not bump snapshot again
    r2 = await client.post("/api/v1/onboarding/submit", headers=headers, json=submit_payload)
    assert r2.status_code == 200
    assert r2.json()["snapshot_version"] == snap1

    # ttl_5501 moved to /api/v1/watched; ttl_8802 (OLD_BW) and ttl_3030 (NOT_FOR_ME) hidden
    watched = (await client.get("/api/v1/watched", headers=headers)).json()
    assert any(i["title_id"] == "ttl_5501" and i["watched_status"] == "WATCHED" for i in watched["items"])

    home = (await client.get("/api/v1/home", headers=headers)).json()
    assert home["onboarding_required"] is False
    assert home["watched_count"] >= 1
    shelf_ids = {c["title_id"] for s in home["shelves"] for c in s["items"]}
    assert "ttl_5501" not in shelf_ids
    assert "ttl_8802" not in shelf_ids
    assert "ttl_3030" not in shelf_ids


async def test_outbox_idempotency_and_clock_skew(client, app_instance):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db

    batch = {
        "batch_id": "bat_idemp_01",
        "sent_at": "2020-01-01T00:05:00Z",
        "events": [
            {
                "event_id": "evt_skew_01",
                "event_type": "PLAYBACK_PROGRESS",
                "client_timestamp": "2020-01-01T00:01:00Z",  # Pre-2025 RTC reset!
                "payload": {
                    "title_id": "ttl_1042",
                    "episode_id": "ep_1042_s02_e04",
                    "season_number": 2,
                    "episode_number": 4,
                    "position_sec": 1425,
                    "duration_sec": 2880,
                    "is_rewatch": False,
                },
            },
            {
                "event_id": "evt_binge_01",
                "event_type": "BINGE_CONTINUED",
                "client_timestamp": "2026-11-26T19:02:00Z",
                "payload": {
                    "title_id": "ttl_1042",
                    "from_episode_id": "ep_1042_s02_e03",
                    "to_episode_id": "ep_1042_s02_e04",
                    "trigger": "AUTO_TIMER",
                },
            },
        ],
    }

    r1 = await client.post("/api/v1/sync/events", headers=headers, json=batch)
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["accepted_event_ids"] == ["evt_skew_01", "evt_binge_01"]
    assert d1["duplicate_event_ids"] == []

    # Verify clock skew was corrected from 2020 to current server year (>= 2025)
    prog = await db.fetchone(
        "SELECT updated_at, position_sec FROM watch_progress WHERE profile_id = 'prof_grandma_01' AND episode_id = 'ep_1042_s02_e04'"
    )
    assert prog is not None
    assert prog["updated_at"] >= "2025-01-01T00:00:00Z"
    assert int(prog["position_sec"]) == 1425

    weights_after_first = await get_decayed_weights(db, "prof_grandma_01")
    detective_w1 = weights_after_first[("TOPIC", "DETECTIVE_MYSTERY")]
    assert detective_w1 > 0

    # Retry identical batch -> both returned in duplicate_event_ids, weight unchanged
    r2 = await client.post("/api/v1/sync/events", headers=headers, json=batch)
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["accepted_event_ids"] == []
    assert d2["duplicate_event_ids"] == ["evt_skew_01", "evt_binge_01"]

    weights_after_dup = await get_decayed_weights(db, "prof_grandma_01")
    assert abs(weights_after_dup[("TOPIC", "DETECTIVE_MYSTERY")] - detective_w1) < 1e-6


async def test_lww_exceptions_completed_rewatch_and_curator_override(client, app_instance):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db
    base_dt = utc_now()
    t0 = to_iso_utc(base_dt - timedelta(seconds=30))
    t_plus_20 = to_iso_utc(base_dt - timedelta(seconds=10))
    t_curator = to_iso_utc(base_dt + timedelta(seconds=120))

    # 1. EPISODE_COMPLETED at t0, then late PLAYBACK_PROGRESS within 60s (t0 + 20s) -> COMPLETED wins!
    r1 = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_lww_1",
            "events": [
                {
                    "event_id": "evt_comp_1",
                    "event_type": "EPISODE_COMPLETED",
                    "client_timestamp": t0,
                    "payload": {
                        "title_id": "ttl_5501",
                        "episode_id": "ep_ttl_5501_movie",
                        "season_number": 0,
                        "episode_number": 0,
                        "watched_percent": 95.0,
                        "is_season_finale": False,
                        "is_series_finale": True,
                    },
                },
                {
                    "event_id": "evt_late_prog_1",
                    "event_type": "PLAYBACK_PROGRESS",
                    "client_timestamp": t_plus_20,
                    "payload": {
                        "title_id": "ttl_5501",
                        "episode_id": "ep_ttl_5501_movie",
                        "season_number": 0,
                        "episode_number": 0,
                        "position_sec": 3000,
                        "duration_sec": 6420,
                        "is_rewatch": False,
                    },
                },
            ],
        },
    )
    assert r1.status_code == 200
    row = await db.fetchone(
        "SELECT is_completed, position_sec FROM watch_progress WHERE profile_id = 'prof_grandma_01' AND episode_id = 'ep_ttl_5501_movie'"
    )
    assert int(row["is_completed"]) == 1

    # 2. REWATCH_STARTED legitimately resets position to 0 and brings movie back into Continue Watching
    r2 = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_rewatch_1",
            "events": [
                {
                    "event_id": "evt_rewatch_1",
                    "event_type": "REWATCH_STARTED",
                    "client_timestamp": to_iso_utc(base_dt),
                    "payload": {
                        "title_id": "ttl_5501",
                        "episode_id": "ep_ttl_5501_movie",
                    },
                }
            ],
        },
    )
    assert r2.status_code == 200
    row2 = await db.fetchone(
        "SELECT is_completed, position_sec, is_rewatch FROM watch_progress WHERE profile_id = 'prof_grandma_01' AND episode_id = 'ep_ttl_5501_movie'"
    )
    assert int(row2["is_completed"]) == 0
    assert int(row2["position_sec"]) == 0
    assert int(row2["is_rewatch"]) == 1

    home = (await client.get("/api/v1/home", headers=headers)).json()
    assert any(c["title_id"] == "ttl_5501" for c in home["continue_watching"])

    # 3. Simulate newer CURATOR_ADMIN edit -> returned in progress_overrides[]
    await db.execute(
        """
        INSERT INTO watch_progress (
            profile_id, title_id, episode_id, season_number, episode_number,
            position_sec, duration_sec, is_completed, is_rewatch, source,
            updated_at, server_received_at
        ) VALUES ('prof_grandma_01', 'ttl_2088', 'ep_2088_s01_e01', 1, 1, 600, 3000, 0, 0, 'CURATOR_ADMIN', ?, ?)
        """,
        (t_curator, t_curator),
    )
    r3 = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_override_1",
            "events": [
                {
                    "event_id": "evt_older_tv_prog",
                    "event_type": "PLAYBACK_PROGRESS",
                    "client_timestamp": to_iso_utc(base_dt),
                    "payload": {
                        "title_id": "ttl_2088",
                        "episode_id": "ep_2088_s01_e01",
                        "season_number": 1,
                        "episode_number": 1,
                        "position_sec": 120,
                        "duration_sec": 3000,
                        "is_rewatch": False,
                    },
                }
            ],
        },
    )
    assert r3.status_code == 200
    overrides = r3.json()["progress_overrides"]
    assert any(
        o["title_id"] == "ttl_2088"
        and o["episode_id"] == "ep_2088_s01_e01"
        and o["position_sec"] == 600
        and o["source"] == "CURATOR_ADMIN"
        for o in overrides
    )


async def test_bad_voiceover_does_not_penalize_genre_and_switches_studio(client, app_instance):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db

    # Resolve ttl_3011 (Мисс Марпл: Пифагор, Культура ТВ, LostFilm)
    res1 = await client.post(
        "/api/v1/playback/resolve",
        headers=headers,
        json={"title_id": "ttl_3011", "episode_id": "ep_3011_s01_e01", "max_height": 1080},
    )
    assert res1.status_code == 200
    first_audio = res1.json()["audio_label"]
    assert "Пифагор" in first_audio

    weights_before = await get_decayed_weights(db, "prof_grandma_01")
    det_before = weights_before.get(("TOPIC", "DETECTIVE_MYSTERY"), 0.0)

    # User answers DISLIKED with BAD_VOICEOVER
    sync = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_bad_vo",
            "events": [
                {
                    "event_id": "evt_bad_vo_1",
                    "event_type": "SURVEY_ANSWERED",
                    "client_timestamp": to_iso_utc(utc_now()),
                    "payload": {
                        "title_id": "ttl_3011",
                        "trigger": "SEASON_END",
                        "step1_choice": "DISLIKED",
                        "step2_reason_code": "BAD_VOICEOVER",
                        "auto_dismissed": False,
                    },
                }
            ],
        },
    )
    assert sync.status_code == 200

    # Genre weight MUST NOT be penalized!
    weights_after = await get_decayed_weights(db, "prof_grandma_01")
    det_after = weights_after.get(("TOPIC", "DETECTIVE_MYSTERY"), 0.0)
    assert abs(det_after - det_before) < 1e-6

    # Next playback resolve automatically avoids the penalized studio (Пифагор)
    res2 = await client.post(
        "/api/v1/playback/resolve",
        headers=headers,
        json={"title_id": "ttl_3011", "episode_id": "ep_3011_s01_e02", "max_height": 1080},
    )
    assert res2.status_code == 200
    assert "Пифагор" not in res2.json()["audio_label"]


async def test_neutral_dismiss_dropped_and_diagnostics_events(client, app_instance):
    _reg, headers = await register_tv_device(client)
    db = app_instance.state.db
    now_str = to_iso_utc(utc_now())

    before_notifs = len(beacon_bridge.recent_notifications)
    sync = await client.post(
        "/api/v1/sync/events",
        headers=headers,
        json={
            "batch_id": "bat_signals_1",
            "events": [
                {
                    "event_id": "evt_neutral_1",
                    "event_type": "BINGE_CANCELLED",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_1042", "from_episode_id": "ep_1042_s01_e01", "to_episode_id": "ep_1042_s01_e02"},
                },
                {
                    "event_id": "evt_neutral_2",
                    "event_type": "BINGE_SLEEP_STOPPED",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_1042", "paused_at_episode_id": "ep_1042_s01_e02", "unattended_count": 3},
                },
                {
                    "event_id": "evt_dismiss_1",
                    "event_type": "CARD_OPENED_AND_DISMISSED",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_5504", "source": "HOME_SHELF", "dwell_time_ms": 4200},
                },
                {
                    "event_id": "evt_drop_1",
                    "event_type": "DROPPED_EARLY",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_3030", "episode_id": "ep_3030_s01_e01", "watched_sec": 300, "duration_sec": 3600, "watched_percent": 8.3},
                },
                {
                    "event_id": "evt_rec_1",
                    "event_type": "PLAYBACK_RECOVERY",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_1042", "episode_id": "ep_1042_s01_e01", "reason": "VIDEO_FRAME_STALL", "attempt": 1, "resolution_height": 1080},
                },
                {
                    "event_id": "evt_err_1",
                    "event_type": "PLAYBACK_ERROR",
                    "client_timestamp": now_str,
                    "payload": {"title_id": "ttl_1042", "episode_id": "ep_1042_s01_e01", "error_code": "HTTP_410", "http_status": 410, "resolution_height": 1080},
                },
            ],
        },
    )
    assert sync.status_code == 200
    assert len(sync.json()["accepted_event_ids"]) == 6

    # Verify DROPPED_EARLY hid ttl_3030 and CARD_OPENED_AND_DISMISSED set 7-day dismissed_until
    st_drop = await db.fetchone(
        "SELECT watch_state FROM profile_title_state WHERE profile_id = 'prof_grandma_01' AND title_id = 'ttl_3030'"
    )
    assert st_drop["watch_state"] == "DROPPED"

    st_dis = await db.fetchone(
        "SELECT dismissed_until FROM profile_title_state WHERE profile_id = 'prof_grandma_01' AND title_id = 'ttl_5504'"
    )
    assert st_dis["dismissed_until"] is not None

    # Diagnostics stored & PLAYBACK_ERROR sent Beacon notification
    diags = await db.fetchall("SELECT event_type FROM playback_diagnostics")
    assert {d["event_type"] for d in diags} == {"PLAYBACK_RECOVERY", "PLAYBACK_ERROR"}
    assert len(beacon_bridge.recent_notifications) == before_notifs + 1


def test_time_decay_and_survey_policy_tiers():
    t0 = datetime(2026, 10, 1, 0, 0, 0, tzinfo=timezone.utc)
    t35 = t0 + timedelta(days=35)
    t70 = t0 + timedelta(days=70)
    assert abs(decay_weight(10.0, to_iso_utc(t0), t35, 35.0) - 5.0) < 1e-6
    assert abs(decay_weight(10.0, to_iso_utc(t0), t70, 35.0) - 2.5) < 1e-6

    p_low = compute_survey_policy(0.20)
    assert p_low.cooldown_completed_titles == 0
    assert p_low.ask_step2 is True

    p_mid = compute_survey_policy(0.50)
    assert p_mid.cooldown_completed_titles == 1
    assert p_mid.ask_step2 is True

    p_high = compute_survey_policy(0.85)
    assert p_high.cooldown_completed_titles == 4
    assert p_high.ask_step2 is False
