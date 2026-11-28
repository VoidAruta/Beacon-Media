"""WebSocket endpoint /ws/v1/device/{device_id} matching BACKEND_CONTRACT.md §3."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.security import record_auth_failure, verify_device_token

logger = logging.getLogger("beacon.ws")
router = APIRouter(tags=["ws-v1"])


@router.websocket("/ws/v1/device/{device_id}")
async def device_websocket(
    websocket: WebSocket,
    device_id: str,
    profile_id: str | None = Query(default=None),
    token: str | None = Query(default=None),
) -> None:
    db = websocket.app.state.db
    ws_manager = websocket.app.state.ws_manager
    client_ip = websocket.client.host if websocket.client else "unknown"

    # Authenticate via X-Device-Token header or ?token=... query parameter
    auth_token = websocket.headers.get("x-device-token") or token
    device = await verify_device_token(db, device_id, auth_token)
    if device is None:
        record_auth_failure(
            websocket.app,
            client_ip=client_ip,
            path=f"/ws/v1/device/{device_id}",
            code="WS_INVALID_TOKEN",
            device_id=device_id,
            has_token=bool(auth_token),
            profile_id=profile_id,
        )
        await websocket.close(code=4401, reason="Invalid device token")
        return

    if profile_id:
        prof = await db.fetchone(
            "SELECT profile_id FROM profiles WHERE profile_id = ?",
            (profile_id,),
        )
        if prof is None:
            record_auth_failure(
                websocket.app,
                client_ip=client_ip,
                path=f"/ws/v1/device/{device_id}",
                code="WS_UNKNOWN_PROFILE",
                device_id=device_id,
                has_token=True,
                profile_id=profile_id,
            )
            await websocket.close(code=4404, reason="Unknown profile_id")
            return

    await websocket.accept()
    logger.info("WS connected: device_id=%s profile_id=%s from %s", device_id, profile_id or "-", client_ip)
    await ws_manager.register_connection(db, device_id, websocket)

    try:
        while True:
            raw = await websocket.receive_json()
            if isinstance(raw, dict):
                await ws_manager.handle_incoming_message(db, device_id, websocket, raw)
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.close(code=1011)
        except Exception:
            pass
    finally:
        logger.info("WS disconnected: device_id=%s", device_id)
        await ws_manager.unregister_connection(db, device_id, websocket)
