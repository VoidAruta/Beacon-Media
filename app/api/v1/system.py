"""System healthcheck, profiles listing, and device registration (/api/v1/)."""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request

from app.core.config import default_remote_config
from app.core.errors import ApiError
from app.core.security import (
    clear_auth_failures,
    generate_device_token,
    get_db,
    is_pairing_required,
    record_auth_failure,
    verify_pairing_pin,
)
from app.core.time_utils import now_iso
from app.db.connection import Database
from app.schemas.tv_v1 import (
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    HealthResponse,
    ProfilesResponse,
    ProfileSummary,
    RemoteConfigFull,
)

logger = logging.getLogger("beacon.system")
router = APIRouter(tags=["system-v1"])


def _build_health(request: Request) -> HealthResponse:
    settings = request.app.state.settings
    return HealthResponse(
        status="ok",
        service=settings.service_name,
        api_version=settings.api_version,
        healthcheck_url=settings.healthcheck_url,
        server_time=now_iso(),
        pairing_required=is_pairing_required(),
    )


@router.get("/health", response_model=HealthResponse)
async def root_health(request: Request) -> HealthResponse:
    return _build_health(request)


@router.get("/api/v1/health", response_model=HealthResponse)
async def api_v1_health(request: Request) -> HealthResponse:
    return _build_health(request)


@router.get("/api/v1/profiles", response_model=ProfilesResponse)
async def list_profiles(db: Database = Depends(get_db)) -> ProfilesResponse:
    rows = await db.fetchall(
        """
        SELECT profile_id, display_name, ui_mode, onboarding_completed, content_filters_summary
        FROM profiles
        ORDER BY CASE ui_mode WHEN 'senior_tv' THEN 0 ELSE 1 END, profile_id ASC
        """
    )
    return ProfilesResponse(
        profiles=[
            ProfileSummary(
                profile_id=str(r["profile_id"]),
                display_name=str(r["display_name"]),
                ui_mode=str(r["ui_mode"]),  # type: ignore[arg-type]
                onboarding_completed=bool(r["onboarding_completed"]),
                content_filters_summary=str(r["content_filters_summary"]),
            )
            for r in rows
        ]
    )


@router.post("/api/v1/devices/register", response_model=DeviceRegisterResponse)
async def register_device(
    payload: DeviceRegisterRequest,
    request: Request,
    db: Database = Depends(get_db),
) -> DeviceRegisterResponse:
    client_ip = request.client.host if request.client else "unknown"
    if not verify_pairing_pin(payload.pairing_pin):
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path="/api/v1/devices/register",
            code="INVALID_PAIRING_PIN",
            device_id=payload.device_id,
            has_token=bool(payload.pairing_pin),
            profile_id=payload.profile_id,
        )
        raise ApiError(
            status_code=401,
            code="INVALID_PAIRING_PIN",
            message="Invalid or missing pairing PIN",
            retryable=False,
        )

    profile = await db.fetchone(
        "SELECT profile_id, display_name, remote_config_json FROM profiles WHERE profile_id = ?",
        (payload.profile_id,),
    )
    if profile is None:
        record_auth_failure(
            request.app,
            client_ip=client_ip,
            path="/api/v1/devices/register",
            code="PROFILE_NOT_FOUND",
            device_id=payload.device_id,
            profile_id=payload.profile_id,
        )
        raise ApiError(
            status_code=404,
            code="PROFILE_NOT_FOUND",
            message=f"Profile '{payload.profile_id}' not found",
            retryable=False,
        )

    now = now_iso()
    token = generate_device_token()
    hw_json = payload.hardware.model_dump_json() if payload.hardware else "{}"

    await db.execute(
        """
        INSERT INTO devices (
            device_id, device_name, device_token, profile_id, hardware_json,
            last_seen_at, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(device_id) DO UPDATE SET
            device_name = excluded.device_name,
            device_token = excluded.device_token,
            profile_id = excluded.profile_id,
            hardware_json = excluded.hardware_json,
            last_seen_at = excluded.last_seen_at,
            updated_at = excluded.updated_at
        """,
        (
            payload.device_id,
            payload.device_name,
            token,
            payload.profile_id,
            hw_json,
            now,
            now,
            now,
        ),
    )

    clear_auth_failures(request.app, device_id=payload.device_id, client_ip=client_ip)
    logger.info(
        "Device registered from %s: device_id=%s name=%s profile_id=%s",
        client_ip,
        payload.device_id,
        payload.device_name,
        payload.profile_id,
    )
    ws_manager = getattr(request.app.state, "ws_manager", None)
    if ws_manager is not None:
        ws_manager.publish_curator_event(
            "device_registered",
            {
                "device_id": payload.device_id,
                "device_name": payload.device_name,
                "profile_id": str(profile["profile_id"]),
            },
        )

    try:
        raw_cfg = json.loads(str(profile["remote_config_json"]))
    except Exception:
        raw_cfg = default_remote_config()

    return DeviceRegisterResponse(
        device_id=payload.device_id,
        device_token=token,
        profile_id=str(profile["profile_id"]),
        profile_name=str(profile["display_name"]),
        server_time=now,
        remote_config=RemoteConfigFull(**raw_cfg),
    )
