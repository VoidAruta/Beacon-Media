"""Onboarding quiz (/api/v1/onboarding/quiz) and submission (/api/v1/onboarding/submit)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from app.core.security import DeviceContext, get_db, require_device_context
from app.db.connection import Database
from app.schemas.tv_v1 import (
    OnboardingQuizResponse,
    OnboardingSubmitRequest,
    OnboardingSubmitResponse,
)
from app.services.onboarding_service import get_onboarding_quiz, submit_onboarding

router = APIRouter(prefix="/api/v1", tags=["onboarding-v1"])


@router.get("/onboarding/quiz", response_model=OnboardingQuizResponse)
async def onboarding_quiz(
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> OnboardingQuizResponse:
    return await get_onboarding_quiz(db, ctx.profile)


@router.post("/onboarding/submit", response_model=OnboardingSubmitResponse)
async def onboarding_submit(
    payload: OnboardingSubmitRequest,
    request: Request,
    ctx: DeviceContext = Depends(require_device_context),
    db: Database = Depends(get_db),
) -> OnboardingSubmitResponse:
    settings = request.app.state.settings
    return await submit_onboarding(
        db=db,
        profile_id=ctx.profile_id,
        payload=payload,
        half_life_days=settings.decay_half_life_days,
    )
