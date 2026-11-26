import hashlib
import hmac
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from dotenv import load_dotenv
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel
import razorpay
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from src.database.models import PaymentTransaction, User
from src.database.session import get_db

load_dotenv()

router = APIRouter(prefix="/api/payments", tags=["payments"])

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET")
BASE_APP_URL = os.getenv("BASE_APP_URL", "https://politymentor.com")

razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

# Authoritative server-side pricing catalog (prevents client-side price tampering)
PLAN_CATALOG = {
    "PRO_MONTHLY": {
        "amount_in_paise": 19900,
        "duration_days": 30,
        "label": "Polity Mentor Pro (Monthly)",
    },
    "PRO_6_MONTHS": {
        "amount_in_paise": 89900,
        "duration_days": 180,
        "label": "Polity Mentor Pro (6-Month Exam Pass)",
    },
    "PRO_ANNUAL": {
        "amount_in_paise": 149900,
        "duration_days": 365,
        "label": "Polity Mentor Pro (Annual Mastery)",
    },
}

# Creator / Telegram affiliate promo codes (percentage discount)
PROMO_CODES = {
    "KUNAL10": 10,
    "KUNALIO": 10,
    "POLITY10": 10,
    "LAUNCH15": 15,
}

EMPTY_SENTINELS = {"", "null", "none", "undefined"}


def is_1rs_test_mode_enabled() -> bool:
    return os.getenv("ENABLE_1RS_TEST_MODE", "false").strip().lower() == "true"


def normalize_promo_code(promo_code: Optional[str]) -> Optional[str]:
    if not promo_code:
        return None
    cleaned = promo_code.strip()
    if cleaned.lower() in EMPTY_SENTINELS:
        return None
    return cleaned.upper()


def calculate_final_amount(
    tier_requested: str,
    promo_code: Optional[str] = None,
    require_promo: bool = False,
) -> tuple[int, int, str]:
    plan = PLAN_CATALOG.get(tier_requested)
    if not plan:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid subscription tier: {tier_requested}",
        )

    base_amount = plan["amount_in_paise"]
    applied_code = ""
    normalized = normalize_promo_code(promo_code)

    # Safe ₹1 (100 paise) end-to-end test override for all 3 tiers
    if is_1rs_test_mode_enabled() and normalized == "TEST1RS":
        return 100, plan["duration_days"], "TEST1RS"

    if require_promo and not normalized:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter a promo code",
        )

    if normalized:
        discount_pct = PROMO_CODES.get(normalized)
        if discount_pct is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired promo code",
            )
        base_amount = int(round(base_amount * (100 - discount_pct) / 100))
        applied_code = normalized

    return base_amount, plan["duration_days"], applied_code


def _find_tx_by_payment_or_orders(
    db: Session,
    razorpay_payment_id: Optional[str] = None,
    candidate_order_ids: Optional[list[str]] = None,
    for_update: bool = False,
) -> Optional[PaymentTransaction]:
    if razorpay_payment_id:
        stmt = select(PaymentTransaction).where(
            PaymentTransaction.razorpay_payment_id == razorpay_payment_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        tx = db.execute(stmt).scalars().first()
        if tx:
            return tx

    if candidate_order_ids:
        stmt = (
            select(PaymentTransaction)
            .where(PaymentTransaction.razorpay_order_id.in_(candidate_order_ids))
            .order_by(PaymentTransaction.id.desc())
        )
        if for_update:
            stmt = stmt.with_for_update()
        tx = db.execute(stmt).scalars().first()
        if tx:
            return tx

    return None


def activate_user_subscription(
    db: Session,
    firebase_uid: str,
    tier_requested: str,
    razorpay_order_id: Optional[str] = None,
    razorpay_payment_id: Optional[str] = None,
    razorpay_signature: Optional[str] = None,
    candidate_order_ids: Optional[list[str]] = None,
) -> bool:
    """Idempotently marks transaction SUCCESS and extends user subscription by exact plan duration."""
    order_ids = list(
        dict.fromkeys(oid for oid in ([razorpay_order_id] + (candidate_order_ids or [])) if oid)
    )

    if razorpay_payment_id:
        already_paid = (
            db.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.razorpay_payment_id == razorpay_payment_id,
                    PaymentTransaction.status == "SUCCESS",
                )
            )
            .scalars()
            .first()
        )
        if already_paid:
            print(
                f"[SUB_SKIP_ALREADY_FULFILLED] uid={firebase_uid} order_id={already_paid.razorpay_order_id} "
                f"payment_id={razorpay_payment_id}",
                flush=True,
            )
            return False

    tx = _find_tx_by_payment_or_orders(
        db=db,
        razorpay_payment_id=razorpay_payment_id,
        candidate_order_ids=order_ids,
        for_update=True,
    )

    if tx and tx.status == "SUCCESS":
        if razorpay_payment_id and not tx.razorpay_payment_id:
            tx.razorpay_payment_id = razorpay_payment_id
            db.commit()
        print(
            f"[SUB_SKIP_ALREADY_FULFILLED] uid={firebase_uid} order_id={tx.razorpay_order_id} "
            f"payment_id={razorpay_payment_id}",
            flush=True,
        )
        return False

    now = datetime.now(timezone.utc)

    # Atomically claim the transaction row before extending subscription duration
    if tx:
        claimed = (
            db.execute(
                update(PaymentTransaction)
                .where(
                    PaymentTransaction.id == tx.id,
                    PaymentTransaction.status != "SUCCESS",
                )
                .values(
                    status="SUCCESS",
                    razorpay_payment_id=razorpay_payment_id or tx.razorpay_payment_id,
                    razorpay_signature=razorpay_signature or tx.razorpay_signature,
                    verified_at=now,
                )
            ).rowcount
            > 0
        )
        if not claimed:
            db.rollback()
            print(
                f"[SUB_SKIP_ALREADY_FULFILLED] uid={firebase_uid} order_id={tx.razorpay_order_id} "
                f"payment_id={razorpay_payment_id}",
                flush=True,
            )
            return False
    elif order_ids:
        claimed = (
            db.execute(
                update(PaymentTransaction)
                .where(
                    PaymentTransaction.razorpay_order_id.in_(order_ids),
                    PaymentTransaction.status != "SUCCESS",
                )
                .values(
                    status="SUCCESS",
                    razorpay_payment_id=razorpay_payment_id,
                    razorpay_signature=razorpay_signature,
                    verified_at=now,
                )
            ).rowcount
            > 0
        )
        if not claimed:
            db.rollback()
            return False

    plan = PLAN_CATALOG.get(tier_requested, PLAN_CATALOG["PRO_MONTHLY"])
    duration_days = plan["duration_days"]

    user = (
        db.execute(
            select(User)
            .where(User.firebase_uid == firebase_uid)
            .with_for_update()
        )
        .scalars()
        .first()
    )

    base_start = now
    if user and user.current_period_end:
        current_end = user.current_period_end
        if current_end.tzinfo is None:
            current_end = current_end.replace(tzinfo=timezone.utc)
        if current_end > now:
            base_start = current_end

    new_expiry = base_start + timedelta(days=duration_days)

    print(
        f"[SUB_ACTIVATE] uid={firebase_uid} tier={tier_requested} days={duration_days} "
        f"base_start={base_start.isoformat()} new_expiry={new_expiry.isoformat()} "
        f"order_id={razorpay_order_id or (tx.razorpay_order_id if tx else None)} "
        f"payment_id={razorpay_payment_id}",
        flush=True,
    )

    db.execute(
        update(User)
        .where(User.firebase_uid == firebase_uid)
        .values(
            subscription_tier=tier_requested,
            subscription_status="ACTIVE",
            current_period_end=new_expiry,
        )
    )

    db.commit()
    return True


class CreateOrderRequest(BaseModel):
    firebase_uid: str
    tier_requested: str = "PRO_6_MONTHS"
    promo_code: Optional[str] = None
    currency: str = "INR"


class ValidatePromoRequest(BaseModel):
    tier_requested: str = "PRO_6_MONTHS"
    promo_code: str


class VerifyPaymentRequest(BaseModel):
    firebase_uid: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    tier_requested: str = "PRO_6_MONTHS"


@router.post(
    "/validate-promo",
    status_code=status.HTTP_200_OK,
    summary="Validate a creator/referral promo code and return discounted INR amount",
)
async def validate_promo(payload: ValidatePromoRequest):
    final_paise, duration_days, applied_code = calculate_final_amount(
        payload.tier_requested,
        payload.promo_code,
        require_promo=True,
    )
    original_paise = PLAN_CATALOG[payload.tier_requested]["amount_in_paise"]
    discount_pct = 99 if applied_code == "TEST1RS" else PROMO_CODES[applied_code]
    return {
        "valid": True,
        "promo_code": applied_code,
        "discount_percent": discount_pct,
        "status_message": f"Applied {applied_code} ({discount_pct}% off)",
        "original_amount_in_paise": original_paise,
        "final_amount_in_paise": final_paise,
        "final_amount_inr": final_paise // 100,
        "duration_days": duration_days,
    }


@router.post(
    "/create-order",
    status_code=status.HTTP_201_CREATED,
    summary="Create a Razorpay payment order and hosted payment link",
)
async def create_payment_order(
    payload: CreateOrderRequest,
    db: Session = Depends(get_db),
):
    final_amount_paise, duration_days, applied_code = calculate_final_amount(
        payload.tier_requested,
        payload.promo_code,
        require_promo=False,
    )
    plan_label = PLAN_CATALOG[payload.tier_requested]["label"]

    try:
        notes_payload = {
            "firebase_uid": payload.firebase_uid,
            "tier_requested": payload.tier_requested,
            "duration_days": str(duration_days),
            "promo_code": applied_code,
        }

        order_data = {
            "amount": final_amount_paise,
            "currency": payload.currency,
            "receipt": f"rcpt_{payload.firebase_uid[:10]}_{int(datetime.now().timestamp())}",
            "notes": notes_payload,
        }
        rzp_order = razorpay_client.order.create(data=order_data)
        order_id = rzp_order["id"]

        link_notes = {**notes_payload, "order_id": order_id}
        link_data = {
            "amount": final_amount_paise,
            "currency": payload.currency,
            "accept_partial": False,
            "reference_id": order_id,
            "description": plan_label,
            "customer": {
                "name": "Aspirant",
                "email": "aspirant@politymentor.com",
            },
            "notify": {"sms": False, "email": False},
            "reminder_enable": False,
            "notes": link_notes,
            "callback_url": f"{BASE_APP_URL}/homepage",
            "callback_method": "get",
        }
        plink = razorpay_client.payment_link.create(link_data)
        payment_link_url = plink.get("short_url")

        new_tx = PaymentTransaction(
            firebase_uid=payload.firebase_uid,
            razorpay_order_id=order_id,
            amount_in_paise=final_amount_paise,
            currency=payload.currency,
            tier_requested=payload.tier_requested,
            status="CREATED",
            created_at=datetime.now(timezone.utc),
        )
        db.add(new_tx)
        db.commit()

        return {
            "order_id": order_id,
            "amount": final_amount_paise,
            "currency": payload.currency,
            "tier_requested": payload.tier_requested,
            "duration_days": duration_days,
            "promo_code": applied_code,
            "key_id": RAZORPAY_KEY_ID,
            "firebase_uid": payload.firebase_uid,
            "payment_link_url": payment_link_url,
        }

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        print(f"[!] Error creating Razorpay order: {e}", flush=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to generate payment checkout: {str(e)}",
        )


@router.post(
    "/verify",
    status_code=status.HTTP_200_OK,
    summary="Client callback verification for Razorpay checkout",
)
async def verify_payment(
    payload: VerifyPaymentRequest,
    db: Session = Depends(get_db),
):
    generated_signature = hmac.new(
        RAZORPAY_KEY_SECRET.encode("utf-8"),
        f"{payload.razorpay_order_id}|{payload.razorpay_payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(generated_signature, payload.razorpay_signature):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment verification signature",
        )

    existing_tx = _find_tx_by_payment_or_orders(
        db=db,
        razorpay_payment_id=payload.razorpay_payment_id,
        candidate_order_ids=[payload.razorpay_order_id],
    )
    resolved_tier = existing_tx.tier_requested if existing_tx else payload.tier_requested

    activate_user_subscription(
        db=db,
        firebase_uid=payload.firebase_uid,
        tier_requested=resolved_tier,
        razorpay_order_id=payload.razorpay_order_id,
        razorpay_payment_id=payload.razorpay_payment_id,
        razorpay_signature=payload.razorpay_signature,
        candidate_order_ids=[payload.razorpay_order_id],
    )

    return {"status": "SUCCESS", "message": "Subscription upgraded successfully"}


@router.post(
    "/webhook",
    status_code=status.HTTP_200_OK,
    summary="Razorpay webhook for automated server-side verification",
)
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(None),
    x_razorpay_event_id: Optional[str] = Header(None),
    db: Session = Depends(get_db),
):
    if not RAZORPAY_WEBHOOK_SECRET or not x_razorpay_signature:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing webhook secret configuration or signature header",
        )

    body_bytes = await request.body()
    expected_signature = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        body_bytes,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_signature, x_razorpay_signature):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid webhook cryptographic signature",
        )

    event_payload = await request.json()
    event_type = event_payload.get("event")

    allowed_events = {"payment.captured", "payment_link.paid", "order.paid"}
    if event_type not in allowed_events:
        return {"status": "ignored", "event": event_type}

    payload_data = event_payload.get("payload", {})
    payment_entity = payload_data.get("payment", {}).get("entity", {})
    plink_entity = payload_data.get("payment_link", {}).get("entity", {})
    order_entity = payload_data.get("order", {}).get("entity", {})

    if event_type == "payment.captured" and payment_entity.get("status") != "captured":
        return {"status": "ignored", "reason": "payment_not_captured"}

    merged_notes = {}
    for entity in (payment_entity, plink_entity, order_entity):
        if isinstance(entity.get("notes"), dict):
            merged_notes.update(entity["notes"])

    notes_order_id = merged_notes.get("order_id")
    payment_id = payment_entity.get("id")
    if payment_id:
        already_paid = (
            db.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.razorpay_payment_id == payment_id,
                    PaymentTransaction.status == "SUCCESS",
                )
            )
            .scalars()
            .first()
        )
        if already_paid:
            return {"status": "duplicate", "payment_id": payment_id}

    candidate_order_ids = list(
        dict.fromkeys(
            cid
            for cid in [
                notes_order_id,
                plink_entity.get("reference_id"),
                payment_entity.get("order_id"),
                plink_entity.get("order_id"),
                order_entity.get("id"),
            ]
            if cid
        )
    )

    firebase_uid = merged_notes.get("firebase_uid")
    tier = merged_notes.get("tier_requested")

    existing_tx = _find_tx_by_payment_or_orders(
        db=db,
        razorpay_payment_id=payment_id,
        candidate_order_ids=candidate_order_ids,
    )
    if existing_tx:
        firebase_uid = firebase_uid or existing_tx.firebase_uid
        tier = tier or existing_tx.tier_requested

    tier = tier or "PRO_MONTHLY"

    if firebase_uid:
        matched_order_id = (
            existing_tx.razorpay_order_id
            if existing_tx
            else (notes_order_id or (candidate_order_ids[0] if candidate_order_ids else None))
        )
        activate_user_subscription(
            db=db,
            firebase_uid=firebase_uid,
            tier_requested=tier,
            razorpay_order_id=matched_order_id,
            razorpay_payment_id=payment_id,
            candidate_order_ids=candidate_order_ids,
        )

    return {"status": "ok", "event_id": x_razorpay_event_id}