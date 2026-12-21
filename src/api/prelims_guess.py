# src/api/routes/prelims_guess.py
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.database.session import get_db
from src.storage.redis_cache import get_redis_cache

public_router = APIRouter(prefix="/api/prelims-guess", tags=["Prelims Guess Public"])
admin_router = APIRouter(prefix="/api/admin/prelims-guess", tags=["Prelims Guess Admin"])

CACHE_TTL_PUBLIC = 3600  # 1 hour
CLOUDFLARE_ZONE_ID = os.getenv("CLOUDFLARE_ZONE_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")
ADMIN_SECRET = os.getenv("PM_ADMIN_SECRET") or os.getenv("ADMIN_SECRET")


# ─────────────────────────────────────────────────────────────
# Auth & Cache Helpers
# ─────────────────────────────────────────────────────────────
def verify_admin(
    authorization: Optional[str] = Header(None),
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
):
    if not ADMIN_SECRET:
        return True
    token = x_admin_secret
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    elif not token and authorization:
        token = authorization.strip()
    if token != ADMIN_SECRET:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid admin token.")
    return True


def invalidate_guess_cache(r_cache, cohort_year: Optional[int] = None, month_bucket: Optional[str] = None):
    if r_cache:
        try:
            for pattern in ("prelims_guess:public:*",):
                cursor = 0
                while True:
                    cursor, keys = r_cache.scan(cursor=cursor, match=pattern, count=100)
                    if keys:
                        r_cache.delete(*keys)
                    if cursor == 0:
                        break
        except Exception as e:
            print(f"[!] Redis guess purge warning: {e}")

    if CLOUDFLARE_ZONE_ID and CLOUDFLARE_API_TOKEN:
        url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/purge_cache"
        headers = {
            "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
            "Content-Type": "application/json",
        }
        files = ["https://politymentor.com/api/prelims-guess"]
        if cohort_year and month_bucket:
            files.append(
                f"https://politymentor.com/api/prelims-guess?cohort_year={cohort_year}&month_bucket={month_bucket}"
            )
        try:
            requests.post(url, json={"files": files}, headers=headers, timeout=5)
        except Exception as e:
            print(f"[!] Cloudflare guess purge warning: {e}")


# ─────────────────────────────────────────────────────────────
# Schemas
# ─────────────────────────────────────────────────────────────
class GuessPickCreate(BaseModel):
    cohort_year: int = Field(2027, ge=2024, le=2035)
    month_bucket: str = Field(..., min_length=7, max_length=7, description="YYYY-MM")
    slot_rank: int = Field(..., ge=1, le=500)
    issue_slug: str = Field(..., min_length=2, max_length=255)
    prelims_fit_score: float = Field(70.0, ge=0.0, le=100.0)
    guess_reason: str = Field("", max_length=2000)
    likely_trap_type: str = Field("institutional_mandate_scope", max_length=120)
    status: str = Field("draft", pattern="^(draft|published|archived)$")
    snapshot_hash: str = Field("manual", max_length=64)
    locked: bool = False


class GuessPickUpdate(BaseModel):
    cohort_year: Optional[int] = Field(None, ge=2024, le=2035)
    month_bucket: Optional[str] = Field(None, min_length=7, max_length=7)
    slot_rank: Optional[int] = Field(None, ge=1, le=500)
    issue_slug: Optional[str] = Field(None, min_length=2, max_length=255)
    prelims_fit_score: Optional[float] = Field(None, ge=0.0, le=100.0)
    guess_reason: Optional[str] = Field(None, max_length=2000)
    likely_trap_type: Optional[str] = Field(None, max_length=120)
    status: Optional[str] = Field(None, pattern="^(draft|published|archived)$")
    snapshot_hash: Optional[str] = Field(None, max_length=64)
    locked: Optional[bool] = None


class BulkActionPayload(BaseModel):
    ids: List[int]
    action: str = Field(..., pattern="^(publish|draft|archive|lock|unlock|delete)$")


def _serialize_row(r: Any) -> Dict[str, Any]:
    m = dict(r._mapping)
    for k in ("locked_at", "created_at", "updated_at", "last_updated_at"):
        if k in m and isinstance(m[k], datetime):
            m[k] = m[k].isoformat()
    if "prelims_fit_score" in m and m["prelims_fit_score"] is not None:
        m["prelims_fit_score"] = float(m["prelims_fit_score"])
    return m


# ─────────────────────────────────────────────────────────────
# 1. PUBLIC FRONTEND ENDPOINTS (/api/prelims-guess)
# ─────────────────────────────────────────────────────────────
@public_router.get("", summary="Public published Prelims Guess Picks for website")
def get_public_guess_picks(
    response: Response,
    cohort_year: int = Query(2027, ge=2024, le=2035),
    month_bucket: Optional[str] = Query(None, description="YYYY-MM; defaults to latest bucket"),
    trap_type: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    start_time = time.perf_counter()
    bucket_key = (month_bucket or "latest").strip()
    trap_key = (trap_type or "all").strip().lower()
    cache_key = f"prelims_guess:public:y={cohort_year}:b={bucket_key}:t={trap_key}:o={offset}:l={limit}"

    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                ms = (time.perf_counter() - start_time) * 1000
                response.headers["Cache-Control"] = f"public, max-age=300, s-maxage={CACHE_TTL_PUBLIC}, stale-while-revalidate=120"
                response.headers["X-Cache"] = "HIT"
                response.headers["X-Response-Time"] = f"{ms:.2f}ms"
                return json.loads(cached)
        except Exception:
            pass

    active_bucket = month_bucket
    if not active_bucket:
        active_bucket = db.execute(
            text("""
                SELECT month_bucket
                FROM public.prelims_guess_picks
                WHERE cohort_year = :y AND status = 'published'
                ORDER BY month_bucket DESC
                LIMIT 1
            """),
            {"y": cohort_year},
        ).scalar()

    if not active_bucket:
        return {"cohort_year": cohort_year, "month_bucket": None, "total": 0, "items": []}

    where_extra = "AND p.likely_trap_type = :trap" if trap_type else ""
    params: Dict[str, Any] = {
        "y": cohort_year,
        "b": active_bucket,
        "limit": limit,
        "offset": offset,
    }
    if trap_type:
        params["trap"] = trap_type.strip()

    rows = db.execute(
        text(f"""
            SELECT
                p.id, p.cohort_year, p.month_bucket, p.slot_rank, p.issue_slug,
                p.prelims_fit_score, p.guess_reason, p.likely_trap_type,
                p.status, p.snapshot_hash, p.locked_at,
                d.title, d.chapter_name, d.canonical_summary, d.last_updated_at
            FROM public.prelims_guess_picks p
            LEFT JOIN public.issue_dossiers d ON d.issue_slug = p.issue_slug
            WHERE p.cohort_year = :y
              AND p.month_bucket = :b
              AND p.status = 'published'
              {where_extra}
            ORDER BY p.slot_rank ASC, p.prelims_fit_score DESC
            LIMIT :limit OFFSET :offset
        """),
        params,
    ).fetchall()

    total = db.execute(
        text(f"""
            SELECT COUNT(*)
            FROM public.prelims_guess_picks p
            WHERE p.cohort_year = :y
              AND p.month_bucket = :b
              AND p.status = 'published'
              {where_extra}
        """),
        params,
    ).scalar() or 0

    payload = {
        "cohort_year": cohort_year,
        "month_bucket": active_bucket,
        "total": total,
        "items": [_serialize_row(r) for r in rows],
    }

    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_PUBLIC, json.dumps(payload))
        except Exception:
            pass

    ms = (time.perf_counter() - start_time) * 1000
    response.headers["Cache-Control"] = f"public, max-age=300, s-maxage={CACHE_TTL_PUBLIC}, stale-while-revalidate=120"
    response.headers["X-Cache"] = "MISS"
    response.headers["X-Response-Time"] = f"{ms:.2f}ms"
    return payload


@public_router.get("/buckets", summary="List available published cohort/month buckets")
def get_public_buckets(
    cohort_year: int = Query(2027),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        text("""
            SELECT month_bucket, COUNT(*) AS published_count
            FROM public.prelims_guess_picks
            WHERE cohort_year = :y AND status = 'published'
            GROUP BY month_bucket
            ORDER BY month_bucket DESC
        """),
        {"y": cohort_year},
    ).fetchall()
    return [{"month_bucket": r[0], "published_count": int(r[1])} for r in rows]


# ─────────────────────────────────────────────────────────────
# 2. ADMIN BACK-OFFICE ENDPOINTS (/api/admin/prelims-guess)
# ─────────────────────────────────────────────────────────────
@admin_router.get("", summary="List all Prelims Guess picks for Back Office")
def admin_list_guess_picks(
    cohort_year: Optional[int] = Query(2027),
    month_bucket: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    trap_type: Optional[str] = Query(None),
    locked_only: Optional[bool] = Query(None),
    search: Optional[str] = Query(None),
    sort_by: str = Query("slot_rank", pattern="^(slot_rank|prelims_fit_score|issue_slug|status|locked_at)$"),
    sort_dir: str = Query("asc", pattern="^(asc|desc)$"),
    db: Session = Depends(get_db),
    _=Depends(verify_admin),
):
    clauses = ["1=1"]
    params: Dict[str, Any] = {}

    if cohort_year is not None:
        clauses.append("p.cohort_year = :cohort_year")
        params["cohort_year"] = cohort_year
    if month_bucket:
        clauses.append("p.month_bucket = :month_bucket")
        params["month_bucket"] = month_bucket.strip()
    if status_filter and status_filter != "all":
        clauses.append("p.status = :status")
        params["status"] = status_filter.strip()
    if trap_type and trap_type != "all":
        clauses.append("p.likely_trap_type = :trap_type")
        params["trap_type"] = trap_type.strip()
    if locked_only is True:
        clauses.append("p.locked_at IS NOT NULL")
    elif locked_only is False:
        clauses.append("p.locked_at IS NULL")
    if search and search.strip():
        clauses.append("(p.issue_slug ILIKE :q OR p.guess_reason ILIKE :q OR COALESCE(d.title, '') ILIKE :q)")
        params["q"] = f"%{search.strip()}%"

    where_sql = " AND ".join(clauses)
    order_col = {
        "slot_rank": "p.slot_rank",
        "prelims_fit_score": "p.prelims_fit_score",
        "issue_slug": "p.issue_slug",
        "status": "p.status",
        "locked_at": "p.locked_at",
    }[sort_by]
    order_dir = "ASC" if sort_dir == "asc" else "DESC"

    rows = db.execute(
        text(f"""
            SELECT
                p.id, p.cohort_year, p.month_bucket, p.slot_rank, p.issue_slug,
                p.prelims_fit_score, p.guess_reason, p.likely_trap_type,
                p.status, p.snapshot_hash, p.locked_at,
                d.title, d.chapter_name
            FROM public.prelims_guess_picks p
            LEFT JOIN public.issue_dossiers d ON d.issue_slug = p.issue_slug
            WHERE {where_sql}
            ORDER BY {order_col} {order_dir}, p.id ASC
        """),
        params,
    ).fetchall()

    items = [_serialize_row(r) for r in rows]

    # Distinct metadata for filter dropdowns
    buckets = db.execute(
        text("SELECT DISTINCT month_bucket FROM public.prelims_guess_picks ORDER BY month_bucket DESC")
    ).scalars().all()
    traps = db.execute(
        text("SELECT DISTINCT likely_trap_type FROM public.prelims_guess_picks ORDER BY likely_trap_type ASC")
    ).scalars().all()

    return {
        "items": items,
        "total": len(items),
        "available_buckets": list(buckets),
        "available_traps": list(traps),
    }


@admin_router.get("/dossiers/search", summary="Autocomplete existing issue_slugs from issue_dossiers")
def admin_search_dossiers(
    q: str = Query(..., min_length=2),
    limit: int = Query(15, ge=1, le=50),
    db: Session = Depends(get_db),
    _=Depends(verify_admin),
):
    rows = db.execute(
        text("""
            SELECT issue_slug, title, chapter_name
            FROM public.issue_dossiers
            WHERE issue_slug ILIKE :q OR COALESCE(title, '') ILIKE :q
            ORDER BY last_updated_at DESC NULLS LAST
            LIMIT :limit
        """),
        {"q": f"%{q.strip()}%", "limit": limit},
    ).fetchall()
    return [{"issue_slug": r[0], "title": r[1], "chapter_name": r[2]} for r in rows]


@admin_router.post("", status_code=status.HTTP_201_CREATED, summary="Manually add a Prelims Guess pick")
def admin_create_guess_pick(
    payload: GuessPickCreate,
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
    _=Depends(verify_admin),
):
    exists = db.execute(
        text("SELECT 1 FROM public.issue_dossiers WHERE issue_slug = :slug"),
        {"slug": payload.issue_slug.strip()},
    ).scalar()
    if not exists:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"issue_slug '{payload.issue_slug}' does not exist in public.issue_dossiers.",
        )

    locked_at = datetime.now(timezone.utc) if payload.locked else None
    try:
        row = db.execute(
            text("""
                INSERT INTO public.prelims_guess_picks (
                    cohort_year, month_bucket, slot_rank, issue_slug,
                    prelims_fit_score, guess_reason, likely_trap_type,
                    status, snapshot_hash, locked_at
                )
                VALUES (
                    :cohort_year, :month_bucket, :slot_rank, :issue_slug,
                    :prelims_fit_score, :guess_reason, :likely_trap_type,
                    :status, :snapshot_hash, :locked_at
                )
                RETURNING *
            """),
            {
                "cohort_year": payload.cohort_year,
                "month_bucket": payload.month_bucket.strip(),
                "slot_rank": payload.slot_rank,
                "issue_slug": payload.issue_slug.strip(),
                "prelims_fit_score": payload.prelims_fit_score,
                "guess_reason": payload.guess_reason.strip(),
                "likely_trap_type": payload.likely_trap_type.strip(),
                "status": payload.status,
                "snapshot_hash": payload.snapshot_hash.strip() or "manual",
                "locked_at": locked_at,
            },
        ).fetchone()
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    invalidate_guess_cache(r_cache, payload.cohort_year, payload.month_bucket)
    return _serialize_row(row)


@admin_router.patch("/{pick_id}", summary="Modify any column of a Prelims Guess pick")
def admin_update_guess_pick(
    pick_id: int,
    payload: GuessPickUpdate,
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
    _=Depends(verify_admin),
):
    data = payload.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(status_code=400, detail="No fields provided for update.")

    if "issue_slug" in data and data["issue_slug"]:
        exists = db.execute(
            text("SELECT 1 FROM public.issue_dossiers WHERE issue_slug = :slug"),
            {"slug": data["issue_slug"].strip()},
        ).scalar()
        if not exists:
            raise HTTPException(
                status_code=400,
                detail=f"issue_slug '{data['issue_slug']}' does not exist in issue_dossiers.",
            )

    sets: List[str] = []
    params: Dict[str, Any] = {"id": pick_id}

    for col in (
        "cohort_year",
        "month_bucket",
        "slot_rank",
        "issue_slug",
        "prelims_fit_score",
        "guess_reason",
        "likely_trap_type",
        "status",
        "snapshot_hash",
    ):
        if col in data:
            sets.append(f"{col} = :{col}")
            params[col] = data[col].strip() if isinstance(data[col], str) else data[col]

    if "locked" in data:
        if data["locked"]:
            sets.append("locked_at = COALESCE(locked_at, :now_utc)")
            params["now_utc"] = datetime.now(timezone.utc)
        else:
            sets.append("locked_at = NULL")

    if not sets:
        raise HTTPException(status_code=400, detail="No valid columns to update.")

    try:
        row = db.execute(
            text(f"""
                UPDATE public.prelims_guess_picks
                SET {", ".join(sets)}
                WHERE id = :id
                RETURNING *
            """),
            params,
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Pick not found.")
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

    res = _serialize_row(row)
    invalidate_guess_cache(r_cache, res.get("cohort_year"), res.get("month_bucket"))
    return res


@admin_router.delete("/{pick_id}", status_code=status.HTTP_200_OK, summary="Delete a Prelims Guess pick")
def admin_delete_guess_pick(
    pick_id: int,
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
    _=Depends(verify_admin),
):
    row = db.execute(
        text("DELETE FROM public.prelims_guess_picks WHERE id = :id RETURNING id, cohort_year, month_bucket"),
        {"id": pick_id},
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Pick not found.")
    db.commit()
    invalidate_guess_cache(r_cache, row[1], row[2])
    return {"deleted_id": row[0]}


@admin_router.post("/bulk", summary="Bulk publish/draft/archive/lock/unlock/delete picks")
def admin_bulk_guess_picks(
    payload: BulkActionPayload,
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
    _=Depends(verify_admin),
):
    if not payload.ids:
        return {"affected": 0}

    act = payload.action
    if act == "delete":
        res = db.execute(
            text("DELETE FROM public.prelims_guess_picks WHERE id = ANY(:ids)"),
            {"ids": payload.ids},
        )
    elif act in ("publish", "draft", "archive"):
        status_val = "published" if act == "publish" else ("archived" if act == "archive" else "draft")
        res = db.execute(
            text("UPDATE public.prelims_guess_picks SET status = :s WHERE id = ANY(:ids)"),
            {"s": status_val, "ids": payload.ids},
        )
    elif act == "lock":
        res = db.execute(
            text("UPDATE public.prelims_guess_picks SET locked_at = COALESCE(locked_at, :now_utc) WHERE id = ANY(:ids)"),
            {"now_utc": datetime.now(timezone.utc), "ids": payload.ids},
        )
    elif act == "unlock":
        res = db.execute(
            text("UPDATE public.prelims_guess_picks SET locked_at = NULL WHERE id = ANY(:ids)"),
            {"ids": payload.ids},
        )
    else:
        raise HTTPException(status_code=400, detail="Unsupported action.")

    db.commit()
    invalidate_guess_cache(r_cache)
    return {"action": act, "affected": res.rowcount}