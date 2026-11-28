"""WebSocket gateway tests: auth, PING/PONG, DEVICE_STATE, REMOTE_PLAY, PIN_TO_TOP, SYNC_NOW, ACK."""
from __future__ import annotations

import functools

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_websocket_full_lifecycle_and_commands(tmp_path):
    settings = Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(settings)

    with TestClient(app) as tc:
        # Register device first
        reg = tc.post(
            "/api/v1/devices/register",
            json={
                "device_id": "tv-ws-01",
                "device_name": "Гостиная ТВ",
                "profile_id": "prof_grandma_01",
            },
        )
        assert reg.status_code == 200
        token = reg.json()["device_token"]
        headers = {
            "X-Device-Id": "tv-ws-01",
            "X-Device-Token": token,
            "X-Profile-Id": "prof_grandma_01",
            "X-Client-Version": "1.0.0",
        }

        # 1. Invalid token must fail WS connection
        with pytest.raises(Exception):
            with tc.websocket_connect(
                "/ws/v1/device/tv-ws-01?profile_id=prof_grandma_01&token=bad_tok"
            ):
                pass

        # 2. PIN_TO_TOP while TV is offline still persists to DB and appears on /api/v1/home
        ws_manager = app.state.ws_manager
        db = app.state.db
        pin_res = tc.portal.call(
            functools.partial(
                ws_manager.send_pin_to_top,
                db,
                "prof_grandma_01",
                title_id="ttl_5501",
                badge_text="Совет от семьи",
            )
        )
        assert pin_res["delivered"] is False

        home = tc.get("/api/v1/home", headers=headers)
        assert home.status_code == 200
        pinned = home.json()["pinned_item"]
        assert pinned is not None
        assert pinned["card"]["title_id"] == "ttl_5501"
        assert pinned["badge_text"] == "Совет от семьи"

        # 3. Query-param ?token=... auth works for quick debugging
        with tc.websocket_connect(
            f"/ws/v1/device/tv-ws-01?profile_id=prof_grandma_01&token={token}"
        ) as ws_q:
            ws_q.send_json({"type": "PING", "ts": "2026-11-26T19:09:00Z"})
            assert ws_q.receive_json()["type"] == "PONG"

        # 4. Connect WS with X-Device-Token header
        with tc.websocket_connect(
            "/ws/v1/device/tv-ws-01?profile_id=prof_grandma_01",
            headers={"X-Device-Token": token},
        ) as ws:
            # Heartbeat PING -> PONG
            ws.send_json({"type": "PING", "ts": "2026-11-26T19:10:00Z"})
            pong = ws.receive_json()
            assert pong["type"] == "PONG"
            assert pong["ts"].endswith("Z")

            # DEVICE_STATE persisted
            ws.send_json(
                {
                    "type": "DEVICE_STATE",
                    "ts": "2026-11-26T19:10:05Z",
                    "payload": {
                        "state": "NOW_PLAYING",
                        "title_id": "ttl_1042",
                        "title_name": "Тайны следствия",
                        "episode_id": "ep_1042_s02_e04",
                        "season_number": 2,
                        "episode_number": 4,
                        "position_sec": 1520,
                        "duration_sec": 2880,
                        "external_app_package": None,
                    },
                }
            )
            # Ping again to ensure DEVICE_STATE message was processed before inspecting DB
            ws.send_json({"type": "PING", "ts": "2026-11-26T19:10:06Z"})
            assert ws.receive_json()["type"] == "PONG"

            live = ws_manager.get_live_state("tv-ws-01")
            assert live is not None
            assert live["state"] == "NOW_PLAYING"
            assert live["episode_id"] == "ep_1042_s02_e04"

            # Server sends REMOTE_PLAY -> client receives and sends COMMAND_ACK
            rp_res = tc.portal.call(
                functools.partial(
                    ws_manager.send_remote_play,
                    db,
                    "tv-ws-01",
                    "prof_grandma_01",
                    title_id="ttl_5501",
                    title_name="Любовь и голуби",
                    episode_id="ep_ttl_5501_movie",
                    position_sec=0,
                    force_interrupt=True,
                    ttl_sec=60,
                )
            )
            assert rp_res["delivered"] is True
            cmd_msg = ws.receive_json()
            assert cmd_msg["type"] == "REMOTE_PLAY"
            assert cmd_msg["payload"]["episode_id"] == "ep_ttl_5501_movie"
            assert cmd_msg["expires_at"].endswith("Z")

            ws.send_json(
                {
                    "type": "COMMAND_ACK",
                    "ts": "2026-11-26T19:10:07Z",
                    "payload": {
                        "command_id": cmd_msg["command_id"],
                        "status": "EXECUTED",
                        "reason": None,
                    },
                }
            )

            # Server sends SYNC_NOW -> client receives
            sn_res = tc.portal.call(
                functools.partial(
                    ws_manager.send_sync_now,
                    db,
                    "prof_grandma_01",
                    scopes=["HOME", "WATCHED", "CATALOG"],
                    device_id="tv-ws-01",
                )
            )
            assert sn_res["delivered"] is True
            sync_msg = ws.receive_json()
            assert sync_msg["type"] == "SYNC_NOW"
            assert sync_msg["payload"]["scopes"] == ["HOME", "WATCHED", "CATALOG"]

            ws.send_json({"type": "PING", "ts": "2026-11-26T19:10:08Z"})
            assert ws.receive_json()["type"] == "PONG"

            # Confirm COMMAND_ACK persisted in SQLite
            cmd_row = tc.portal.call(
                db.fetchone,
                "SELECT status FROM device_commands WHERE command_id = ?",
                (cmd_msg["command_id"],),
            )
            assert cmd_row["status"] == "EXECUTED"
