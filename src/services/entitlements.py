from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.database.models import User

IST = timezone(timedelta(hours=5, minutes=30))
PAID_TIERS = {"PRO_MONTHLY", "PRO_6_MONTHS", "PRO_ANNUAL"}
FREE_CHAT_DAILY_LIMIT = 3
FREE_TODAY_UPDATE_LIMIT = 1

FREE_PYQ_CHAPTERS = {1, 2, 3, 4, 5}
FREE_PYQ_ARTICLES = {21, 75, 243, 14}

# Fallback counter if Redis is temporarily unreachable: key -> count
_MEMORY_DAILY_COUNTERS: dict[str, int] = {}


@dataclass
class UserEntitlement:
    firebase_uid: Optional[str]
    is_pro: bool
    tier: str
    status: str
    current_period_end: Optional[datetime]
    daily_chat_limit: Optional[int]
    today_update_limit: Optional[int]


def resolve_user_entitlement(
    db: Session,
    firebase_uid: Optional[str],
) -> UserEntitlement:
    """Resolves whether a user has active paid Pro access based on DB subscription fields."""
    now_utc = datetime.now(timezone.utc)

    if not firebase_uid:
        return UserEntitlement(
            firebase_uid=None,
            is_pro=False,
            tier="FREE",
            status="FREE",
            current_period_end=None,
            daily_chat_limit=FREE_CHAT_DAILY_LIMIT,
            today_update_limit=FREE_TODAY_UPDATE_LIMIT,
        )

    user = (
        db.execute(select(User).where(User.firebase_uid == firebase_uid))
        .scalars()
        .first()
    )

    if not user:
        return UserEntitlement(
            firebase_uid=firebase_uid,
            is_pro=False,
            tier="FREE",
            status="FREE",
            current_period_end=None,
            daily_chat_limit=FREE_CHAT_DAILY_LIMIT,
            today_update_limit=FREE_TODAY_UPDATE_LIMIT,
        )

    period_end = user.current_period_end
    if period_end is not None and period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)

    has_active_window = period_end is not None and period_end > now_utc
    is_paid_tier = (user.subscription_tier or "").upper() in PAID_TIERS
    is_active_status = (user.subscription_status or "").upper() == "ACTIVE"
    is_pro = bool(is_paid_tier and is_active_status and has_active_window)

    return UserEntitlement(
        firebase_uid=user.firebase_uid,
        is_pro=is_pro,
        tier=user.subscription_tier or "FREE",
        status="ACTIVE" if is_pro else "FREE",
        current_period_end=period_end,
        daily_chat_limit=None if is_pro else FREE_CHAT_DAILY_LIMIT,
        today_update_limit=None if is_pro else FREE_TODAY_UPDATE_LIMIT,
    )


def can_access_pyq_chapter(entitlement: UserEntitlement, chapter_number: int) -> bool:
    """Allows chapters 1-5 on free tier, and all chapters for active Pro users."""
    return entitlement.is_pro or (chapter_number in FREE_PYQ_CHAPTERS)


def can_access_pyq_article(entitlement: UserEntitlement, article_number: int) -> bool:
    """Allows articles 21, 75, 243, and 14 on free tier, and all articles for active Pro users."""
    return entitlement.is_pro or (article_number in FREE_PYQ_ARTICLES)


def enforce_daily_chat_quota(
    entitlement: UserEntitlement,
    identifier: Optional[str],
    r_cache=None,
) -> dict[str, Optional[int]]:
    """
    Enforces 3 questions/day (IST) for normal users; unlimited for paid users.
    Returns usage metadata: {"used_today": ..., "remaining_today": ..., "daily_limit": ...}.
    """
    if entitlement.is_pro:
        return {
            "used_today": None,
            "remaining_today": None,
            "daily_limit": None,
        }

    actor_key = (identifier or entitlement.firebase_uid or "anonymous").strip()
    now_ist = datetime.now(IST)
    day_str = now_ist.strftime("%Y-%m-%d")
    redis_key = f"quota:mentor_chat:{day_str}:{actor_key}"

    # Seconds remaining until midnight IST
    next_midnight_ist = (now_ist + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    ttl_seconds = max(60, int((next_midnight_ist - now_ist).total_seconds()))

    current_count = 0
    if r_cache is not None:
        try:
            new_val = r_cache.incr(redis_key)
            if new_val == 1:
                r_cache.expire(redis_key, ttl_seconds)
            current_count = int(new_val)
        except Exception:
            mem_key = f"{day_str}:{actor_key}"
            _MEMORY_DAILY_COUNTERS[mem_key] = _MEMORY_DAILY_COUNTERS.get(mem_key, 0) + 1
            current_count = _MEMORY_DAILY_COUNTERS[mem_key]
    else:
        mem_key = f"{day_str}:{actor_key}"
        _MEMORY_DAILY_COUNTERS[mem_key] = _MEMORY_DAILY_COUNTERS.get(mem_key, 0) + 1
        current_count = _MEMORY_DAILY_COUNTERS[mem_key]

    if current_count > FREE_CHAT_DAILY_LIMIT:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "DAILY_MENTOR_LIMIT_REACHED",
                "message": (
                    f"Normal users can ask up to {FREE_CHAT_DAILY_LIMIT} Mentor Chatbot questions per day. "
                    "Upgrade to Polity Mentor Pro for unlimited questions."
                ),
                "used_today": FREE_CHAT_DAILY_LIMIT,
                "remaining_today": 0,
                "daily_limit": FREE_CHAT_DAILY_LIMIT,
                "upgrade_required": True,
            },
        )

    return {
        "used_today": current_count,
        "remaining_today": max(0, FREE_CHAT_DAILY_LIMIT - current_count),
        "daily_limit": FREE_CHAT_DAILY_LIMIT,
    }