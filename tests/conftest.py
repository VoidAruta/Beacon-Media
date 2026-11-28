"""Pytest fixtures providing isolated SQLite DB, media dir, and ASGI httpx client."""
from __future__ import annotations

from pathlib import Path
from typing import Any, AsyncIterator

import httpx
import pytest

from app.core.beacon_bridge import beacon_bridge
from app.core.config import Settings
from app.main import create_app


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        base_dir=tmp_path,
        data_dir=tmp_path / "data",
        tmp_dir=tmp_path / "tmp",
        seed_demo_on_startup=True,
    )


@pytest.fixture
async def app_instance(test_settings: Settings):
    test_settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    beacon_bridge.clear_secret_overrides()
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        yield app
    beacon_bridge.clear_secret_overrides()


@pytest.fixture
async def client(app_instance) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app_instance)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def register_tv_device(
    client: httpx.AsyncClient,
    *,
    device_id: str = "tv-livingroom-7f3a9c",
    profile_id: str = "prof_grandma_01",
    pairing_pin: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    resp = await client.post(
        "/api/v1/devices/register",
        json={
            "device_id": device_id,
            "device_name": "Телевизор в гостиной",
            "profile_id": profile_id,
            "pairing_pin": pairing_pin,
            "hardware": {
                "model": "MT5867_TV",
                "abi": "armeabi-v7a",
                "ram_mb": 1024,
                "android_sdk": 29,
            },
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    headers = {
        "X-Device-Id": device_id,
        "X-Device-Token": data["device_token"],
        "X-Profile-Id": profile_id,
        "X-Client-Version": "1.0.0",
        "X-Client-Capabilities": "codec=avc;max_h=1080;webp=1;audio=aac2",
    }
    return data, headers
