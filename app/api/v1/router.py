"""Aggregated router for all frozen Android TV /api/v1/ routes."""
from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import catalog, home, onboarding, playback, sync, system, titles, tv

v1_router = APIRouter()
v1_router.include_router(system.router)
v1_router.include_router(home.router)
v1_router.include_router(catalog.router)
v1_router.include_router(titles.router)
v1_router.include_router(playback.router)
v1_router.include_router(onboarding.router)
v1_router.include_router(sync.router)
v1_router.include_router(tv.router)
