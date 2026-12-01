# src/api/routes/entitlements.py
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

from src.database.session import get_db
from src.services.entitlements import (
    FREE_CHAT_DAILY_LIMIT,
    FREE_PYQ_ARTICLES,
    FREE_PYQ_CHAPTERS,
    FREE_TODAY_UPDATE_LIMIT,
    resolve_user_entitlement,
)

router = APIRouter(prefix="/api/v1/entitlements", tags=["Entitlements & Subscription"])


class EntitlementOut(BaseModel):
    firebase_uid: Optional[str] = None
    is_pro: bool
    tier: str
    status: str
    current_period_end: Optional[datetime] = None
    daily_chat_limit: Optional[int] = None
    today_update_limit: Optional[int] = None
    free_pyq_chapters: list[int]
    free_pyq_articles: list[int]


@router.get("/me", response_model=EntitlementOut)
def get_my_entitlement(
    response: Response,
    firebase_uid: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    """
    Lightweight endpoint for FlutterFlow on sign-in, Homepage load, or End Drawer
    to check whether a user currently has active Polity Mentor Pro access.
    """
    entitlement = resolve_user_entitlement(db, firebase_uid)
    response.headers["Cache-Control"] = "private, no-store"

    period_end = entitlement.current_period_end
    if period_end is not None and period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)

    return EntitlementOut(
        firebase_uid=entitlement.firebase_uid,
        is_pro=entitlement.is_pro,
        tier=entitlement.tier,
        status=entitlement.status,
        current_period_end=period_end,
        daily_chat_limit=(
            entitlement.daily_chat_limit
            if entitlement.is_pro
            else FREE_CHAT_DAILY_LIMIT
        ),
        today_update_limit=(
            entitlement.today_update_limit
            if entitlement.is_pro
            else FREE_TODAY_UPDATE_LIMIT
        ),
        free_pyq_chapters=sorted(FREE_PYQ_CHAPTERS),
        free_pyq_articles=sorted(FREE_PYQ_ARTICLES),
    )