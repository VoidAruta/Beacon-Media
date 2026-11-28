"""WebSocket connection registry, heartbeat, state tracking, and curator commands."""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
from datetime import timedelta
from typing import Any

from fastapi import WebSocket

from app.core.time_utils import now_iso, to_iso_utc, utc_now
from app.db.connection import Database

logger = logging.getLogger("beacon.ws")

VALID_DEVICE_STATES = {"IDLE", "NOW_PLAYING", "PAUSED", "ONBOARDING", "EXTERNAL_APP"}
VALID_ACK_STATUSES = {"EXECUTED", "REJECTED", "DEFERRED"}


class DeviceConnectionManager:
    """Tracks live Android TV WebSocket connections and dispatches curator commands."""

    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}
        self._live_states: dict[str, dict[str, Any]] = {}
        self._curator_subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()

    def is_online(self, device_id: str) -> bool:
        return device_id in self._connections

    def get_live_state(self, device_id: str) -> dict[str, Any] | None:
        return self._live_states.get(device_id)

    def subscribe_curator(self) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=64)
        self._curator_subscribers.add(q)
        return q

    def unsubscribe_curator(self, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        self._curator_subscribers.discard(q)

    def publish_curator_event(self, event: str, data: dict[str, Any]) -> None:
        payload = {"event": event, "data": data, "ts": now_iso()}
        for q in list(self._curator_subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def register_connection(
        self, db: Database, device_id: str, websocket: WebSocket
    ) -> None:
        # Close stale socket for same device_id if reconnecting
        old = self._connections.get(device_id)
        if old is not None and old is not websocket:
            try:
                await old.close(code=1000, reason="Replaced by new connection")
            except Exception:
                pass
        self._connections[device_id] = websocket
        now = now_iso()
        await db.execute(
            "UPDATE devices SET ws_connected = 1, last_seen_at = ?, updated_at = ? WHERE device_id = ?",
            (now, now, device_id),
        )
        self.publish_curator_event(
            "device_status",
            {"device_id": device_id, "ws_connected": True, "last_seen_at": now},
        )

    async def unregister_connection(
        self, db: Database, device_id: str, websocket: WebSocket
    ) -> None:
        if self._connections.get(device_id) is websocket:
            self._connections.pop(device_id, None)
        now = now_iso()
        await db.execute(
            "UPDATE devices SET ws_connected = 0, updated_at = ? WHERE device_id = ?",
            (now, device_id),
        )
        self.publish_curator_event(
            "device_status",
            {"device_id": device_id, "ws_connected": False, "last_seen_at": now},
        )

    async def close_all(self) -> None:
        """Gracefully close all active WS connections and curator SSE streams on SIGTERM."""
        items = list(self._connections.items())
        self._connections.clear()
        for _device_id, ws in items:
            try:
                await ws.close(code=1001, reason="Server shutting down")
            except Exception:
                pass
        for q in list(self._curator_subscribers):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                pass
        self._curator_subscribers.clear()

    async def disconnect_device(self, device_id: str) -> None:
        """Disconnect a single device WebSocket when removed by curator."""
        ws = self._connections.pop(device_id, None)
        self._live_states.pop(device_id, None)
        if ws is not None:
            try:
                await ws.close(code=4401, reason="Device removed by curator")
            except Exception:
                pass

    async def handle_incoming_message(
        self,
        db: Database,
        device_id: str,
        websocket: WebSocket,
        message: dict[str, Any],
    ) -> None:
        msg_type = str(message.get("type") or "").upper()
        now = now_iso()

        if msg_type == "PING":
            await websocket.send_json({"type": "PONG", "ts": now})
            await db.execute(
                "UPDATE devices SET last_seen_at = ? WHERE device_id = ?",
                (now, device_id),
            )
            return

        if msg_type == "DEVICE_STATE":
            payload = message.get("payload")
            if not isinstance(payload, dict):
                return
            state_val = str(payload.get("state") or "IDLE").upper()
            if state_val not in VALID_DEVICE_STATES:
                state_val = "IDLE"
            state_record = {
                "state": state_val,
                "title_id": payload.get("title_id"),
                "title_name": payload.get("title_name"),
                "episode_id": payload.get("episode_id"),
                "season_number": payload.get("season_number"),
                "episode_number": payload.get("episode_number"),
                "position_sec": payload.get("position_sec"),
                "duration_sec": payload.get("duration_sec"),
                "external_app_package": payload.get("external_app_package"),
                "updated_at": message.get("ts") or now,
            }
            self._live_states[device_id] = state_record
            await db.execute(
                """
                UPDATE devices
                SET live_state_json = ?, last_seen_at = ?, updated_at = ?
                WHERE device_id = ?
                """,
                (json.dumps(state_record, ensure_ascii=False), now, now, device_id),
            )
            self.publish_curator_event(
                "device_state",
                {"device_id": device_id, "live_state": state_record},
            )
            return

        if msg_type == "COMMAND_ACK":
            payload = message.get("payload")
            if not isinstance(payload, dict):
                return
            command_id = str(payload.get("command_id") or "")
            status = str(payload.get("status") or "").upper()
            reason = payload.get("reason")
            if not command_id or status not in VALID_ACK_STATUSES:
                return
            await db.execute(
                """
                UPDATE device_commands
                SET status = ?, ack_reason = ?, acked_at = ?
                WHERE command_id = ? AND device_id = ?
                """,
                (status, reason, now, command_id, device_id),
            )
            self.publish_curator_event(
                "command_ack",
                {
                    "device_id": device_id,
                    "command_id": command_id,
                    "status": status,
                    "reason": reason,
                },
            )
            return

    async def send_remote_play(
        self,
        db: Database,
        device_id: str,
        profile_id: str,
        *,
        title_id: str,
        title_name: str,
        episode_id: str,
        position_sec: int = 0,
        force_interrupt: bool = True,
        ttl_sec: int = 60,
    ) -> dict[str, Any]:
        now_dt = utc_now()
        issued_at = to_iso_utc(now_dt)
        expires_at = to_iso_utc(now_dt + timedelta(seconds=ttl_sec))
        assert issued_at is not None and expires_at is not None

        command_id = f"cmd_{secrets.token_hex(4)}"
        payload = {
            "title_id": title_id,
            "title_name": title_name,
            "episode_id": episode_id,
            "position_sec": max(0, int(position_sec)),
            "force_interrupt": bool(force_interrupt),
        }
        envelope = {
            "type": "REMOTE_PLAY",
            "command_id": command_id,
            "issued_at": issued_at,
            "expires_at": expires_at,
            "payload": payload,
        }

        delivered = await self._send_if_online(device_id, envelope)
        status = "SENT" if delivered else "EXPIRED"
        await db.execute(
            """
            INSERT INTO device_commands (
                command_id, device_id, profile_id, command_type, payload_json,
                status, issued_at, expires_at
            ) VALUES (?, ?, ?, 'REMOTE_PLAY', ?, ?, ?, ?)
            """,
            (
                command_id,
                device_id,
                profile_id,
                json.dumps(payload, ensure_ascii=False),
                status,
                issued_at,
                expires_at,
            ),
        )
        return {"command_id": command_id, "delivered": delivered, "status": status, "envelope": envelope}

    async def send_pin_to_top(
        self,
        db: Database,
        profile_id: str,
        *,
        title_id: str,
        badge_text: str = "Совет от семьи",
        ttl_hours: int = 24,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist PIN_TO_TOP in DB (works even when TV is offline) and push over WS if online."""
        now_dt = utc_now()
        issued_at = to_iso_utc(now_dt)
        expires_at = to_iso_utc(now_dt + timedelta(hours=ttl_hours))
        assert issued_at is not None and expires_at is not None

        pin_id = f"pin_{secrets.token_hex(4)}"
        # Deactivate previous active pins for this profile
        await db.execute(
            "UPDATE pinned_items SET is_active = 0 WHERE profile_id = ? AND is_active = 1",
            (profile_id,),
        )
        await db.execute(
            """
            INSERT INTO pinned_items (pin_id, profile_id, title_id, badge_text, expires_at, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (pin_id, profile_id, title_id, badge_text, expires_at, issued_at),
        )
        await db.bump_profile_versions(profile_id, home=True)

        command_id = f"cmd_{secrets.token_hex(4)}"
        payload = {
            "title_id": title_id,
            "badge_text": badge_text,
            "expires_at": expires_at,
        }
        envelope = {
            "type": "PIN_TO_TOP",
            "command_id": command_id,
            "issued_at": issued_at,
            "payload": payload,
        }

        target_devices = await self._resolve_target_devices(db, profile_id, device_id)
        delivered_any = False
        for dev_id in target_devices:
            sent = await self._send_if_online(dev_id, envelope)
            if sent:
                delivered_any = True
            await db.execute(
                """
                INSERT INTO device_commands (
                    command_id, device_id, profile_id, command_type, payload_json,
                    status, issued_at, expires_at
                ) VALUES (?, ?, ?, 'PIN_TO_TOP', ?, ?, ?, ?)
                """,
                (
                    f"{command_id}_{dev_id[:6]}" if len(target_devices) > 1 else command_id,
                    dev_id,
                    profile_id,
                    json.dumps(payload, ensure_ascii=False),
                    "SENT" if sent else "PENDING",
                    issued_at,
                    expires_at,
                ),
            )
        return {
            "pin_id": pin_id,
            "command_id": command_id,
            "delivered": delivered_any,
            "envelope": envelope,
        }

    async def send_sync_now(
        self,
        db: Database,
        profile_id: str,
        *,
        scopes: list[str] | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        issued_at = now_iso()
        scope_list = scopes or ["HOME", "WATCHED", "CATALOG"]
        await db.bump_profile_versions(
            profile_id,
            home="HOME" in scope_list or "WATCHED" in scope_list,
            catalog="CATALOG" in scope_list,
            tv="TV" in scope_list,
        )

        command_id = f"cmd_{secrets.token_hex(4)}"
        payload = {"scopes": scope_list}
        envelope = {
            "type": "SYNC_NOW",
            "command_id": command_id,
            "issued_at": issued_at,
            "payload": payload,
        }

        target_devices = await self._resolve_target_devices(db, profile_id, device_id)
        delivered_any = False
        for dev_id in target_devices:
            sent = await self._send_if_online(dev_id, envelope)
            if sent:
                delivered_any = True
            await db.execute(
                """
                INSERT INTO device_commands (
                    command_id, device_id, profile_id, command_type, payload_json,
                    status, issued_at, expires_at
                ) VALUES (?, ?, ?, 'SYNC_NOW', ?, ?, ?, NULL)
                """,
                (
                    f"{command_id}_{dev_id[:6]}" if len(target_devices) > 1 else command_id,
                    dev_id,
                    profile_id,
                    json.dumps(payload, ensure_ascii=False),
                    "SENT" if sent else "PENDING",
                    issued_at,
                ),
            )
        return {"command_id": command_id, "delivered": delivered_any, "envelope": envelope}

    async def _resolve_target_devices(
        self, db: Database, profile_id: str, device_id: str | None
    ) -> list[str]:
        if device_id:
            return [device_id]
        rows = await db.fetchall(
            "SELECT device_id FROM devices WHERE profile_id = ?",
            (profile_id,),
        )
        return [str(r["device_id"]) for r in rows]

    async def _send_if_online(self, device_id: str, envelope: dict[str, Any]) -> bool:
        ws = self._connections.get(device_id)
        if ws is None:
            return False
        try:
            await ws.send_json(envelope)
            return True
        except Exception as exc:
            logger.warning("Failed sending WS command to %s: %s", device_id, exc)
            self._connections.pop(device_id, None)
            return False
