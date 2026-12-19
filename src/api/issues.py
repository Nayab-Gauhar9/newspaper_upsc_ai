# src/api/routes/issues.py
import json
import os
import re
import time
import zoneinfo
from collections import defaultdict
from datetime import datetime, time as dtime, timedelta
from typing import List, Optional, Dict, Any, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status, Response
import requests
from sqlalchemy import select, or_, desc, func
from sqlalchemy.orm import Session, selectinload

from src.database.session import SessionLocal, get_db
from src.database.models import DossierHotScoreModel, IssueDossierModel, IssueGraphEdgeModel
from src.schema.issues import (
    IssueDossierSummaryOut,
    IssueDossierDetailOut,
    GraphEdgeOut,
    PrelimsDrillItemOut,
)
from src.api.schemas import ChapterDossierGroup, DossierSummaryItem
from src.storage.redis_cache import get_redis_cache

router = APIRouter(prefix="/api/issues", tags=["Topic Evolution Engine"])

# Cache Lifespans
CACHE_TTL_2_HOURS = 7200
CACHE_TTL_TODAY = 600       # 10 minutes TTL
CACHE_TTL_DOSSIER = 86400   # 24 hours TTL

IST = zoneinfo.ZoneInfo("Asia/Kolkata")
UTC = zoneinfo.ZoneInfo("UTC")

# Cloudflare Invalidation Credentials
CLOUDFLARE_ZONE_ID = os.getenv("CLOUDFLARE_ZONE_ID")
CLOUDFLARE_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")


def _empty_or_null_to_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or cleaned.lower() in ("null", "none", "undefined", "nan"):
            return None
        return cleaned
    return str(value).strip() or None


def _parse_bounded_int(
    value: Optional[str],
    field_name: str,
    min_val: int,
    max_val: int,
) -> Optional[int]:
    cleaned = _empty_or_null_to_none(value)
    if cleaned is None:
        return None
    try:
        parsed = int(cleaned)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid {field_name}: expected an integer.",
        )
    if parsed < min_val or parsed > max_val:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid {field_name}: must be between {min_val} and {max_val}.",
        )
    return parsed


# ─────────────────────────────────────────────────────────────
# Cache Invalidation Helpers
# ─────────────────────────────────────────────────────────────
def purge_cloudflare_dossier_edge(issue_slug: str):
    """Instructs Cloudflare Edge in Mumbai to purge cached responses for this dossier."""
    if not (CLOUDFLARE_ZONE_ID and CLOUDFLARE_API_TOKEN):
        return

    url = f"https://api.cloudflare.com/client/v4/zones/{CLOUDFLARE_ZONE_ID}/purge_cache"
    headers = {
        "Authorization": f"Bearer {CLOUDFLARE_API_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "files": [
            f"https://politymentor.com/api/issues/{issue_slug}",
            f"https://politymentor.com/api/issues/{issue_slug}/timeline",
            "https://politymentor.com/api/issues/updated-today?limit=10",
            "https://politymentor.com/api/issues/chapters/summary",
            "https://politymentor.com/api/issues/2026/months",
            "https://politymentor.com/api/issues/hot-topics?limit=50",
        ]
    }

    try:
        res = requests.post(url, json=payload, headers=headers, timeout=5)
        print(f"[*] Cloudflare edge purged ({issue_slug}): status {res.status_code}")
    except Exception as e:
        print(f"[!] Cloudflare purge failed for {issue_slug}: {e}")


def invalidate_dossier_cache(issue_slug: str, r_cache):
    """Evicts Redis keys and triggers a Cloudflare Edge purge when a dossier evolves."""
    normalized_slug = issue_slug.strip().lower()

    if r_cache:
        keys_to_purge = [
            f"dossier:detail:{normalized_slug}",
            f"dossier:timeline:{normalized_slug}",
            "dossiers:feed:updated-today:10",
            "dossiers:chapters:summary",
        ]

        try:
            r_cache.delete(*keys_to_purge)

            for pattern in (
                "dossiers:by-chapter:*",
                "dossiers:2026:months:*",
                "dossiers:list:*",
                "dossiers:hot:*",
            ):
                cursor = 0
                while True:
                    cursor, keys = r_cache.scan(cursor=cursor, match=pattern, count=50)
                    if keys:
                        r_cache.delete(*keys)
                    if cursor == 0:
                        break

            print(f"[*] Successfully evicted Redis cache for dossier: {normalized_slug}")
        except Exception as e:
            print(f"[!] Redis invalidation warning: {e}")

    # Purge Cloudflare Edge cache
    purge_cloudflare_dossier_edge(normalized_slug)


# ─────────────────────────────────────────────────────────────
# Utility Serialization & Dialectic Structuring
# ─────────────────────────────────────────────────────────────
def get_ist_today_utc_bounds():
    """Calculates IST 00:00:00 to 23:59:59 converted to UTC timestamps for DB queries."""
    now_ist = datetime.now(IST)
    start_ist = datetime.combine(now_ist.date(), dtime.min, tzinfo=IST)
    end_ist = datetime.combine(now_ist.date(), dtime.max, tzinfo=IST)
    return start_ist.astimezone(UTC), end_ist.astimezone(UTC)


def _split_top_level_semicolons(text: str) -> List[str]:
    """Splits on ';' only when parenthesis depth is 0 so citations stay intact."""
    parts: List[str] = []
    buf: List[str] = []
    depth = 0

    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            if depth > 0:
                depth -= 1
            buf.append(ch)
        elif ch == ";" and depth == 0:
            item = "".join(buf).strip()
            if item:
                parts.append(item)
            buf.clear()
        else:
            buf.append(ch)

    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _extract_balanced_refs(clause: str) -> Tuple[str, List[str]]:
    """Extracts `(Ref: ...)` blocks (handling nested parentheses) and returns clean text + refs."""
    work = clause.strip()
    refs: List[str] = []
    ref_start_re = re.compile(r"\(Ref:\s*", re.IGNORECASE)

    while True:
        m = ref_start_re.search(work)
        if not m:
            break

        start_idx = m.start()
        depth = 0
        end_idx = -1

        for i in range(start_idx, len(work)):
            if work[i] == "(":
                depth += 1
            elif work[i] == ")":
                depth -= 1
                if depth == 0:
                    end_idx = i
                    break

        if end_idx != -1:
            inner = work[m.end():end_idx]
            for r in _split_top_level_semicolons(inner):
                cleaned_r = re.sub(r"\s+", " ", r).strip()
                if cleaned_r:
                    refs.append(cleaned_r)
            work = f"{work[:start_idx]} {work[end_idx + 1:]}".strip()
        else:
            inner = work[m.end():]
            for r in _split_top_level_semicolons(inner):
                cleaned_r = re.sub(r"\s+", " ", r).strip()
                if cleaned_r:
                    refs.append(cleaned_r)
            work = work[:start_idx].strip()
            break

    cleaned_text = re.sub(r"\s+", " ", work)
    cleaned_text = re.sub(r"\s+([.,;:])", r"\1", cleaned_text)

    open_cnt = cleaned_text.count("(")
    close_cnt = cleaned_text.count(")")
    while close_cnt > open_cnt and cleaned_text.endswith(")"):
        cleaned_text = cleaned_text[:-1].rstrip()
        close_cnt -= 1

    return cleaned_text.strip(), refs


def _split_dialectic_claim(core_claim: str) -> Tuple[str, str]:
    """
    Splits `core_claim` into `(raw_thesis, raw_antithesis)` across common markers:
    `| CRITIQUE:`, `| ANTITHESIS:`, newline/whitespace `CRITIQUE:` / `ANTITHESIS:`.
    """
    split_patterns = [
        re.compile(r"\s*\|+\s*(CRITIQUE|ANTITHESIS)\s*[:\-–—]?\s*", re.IGNORECASE),
        re.compile(r"(?:^|[\r\n]+|\s{2,})(CRITIQUE|ANTITHESIS)\s*[:\-–—]\s*", re.IGNORECASE),
    ]

    for pat in split_patterns:
        match = pat.search(core_claim)
        if match:
            raw_thesis = core_claim[:match.start()]
            raw_antithesis = core_claim[match.end():]
            return raw_thesis, raw_antithesis

    return core_claim, ""


def parse_dialectic_sections(core_claim: Optional[str]) -> Dict[str, List[Dict[str, Any]]]:
    """Returns structured `thesis_points` and `antithesis_points` from `core_claim`."""
    if not core_claim or not core_claim.strip():
        return {"thesis_points": [], "antithesis_points": []}

    raw_thesis, raw_antithesis = _split_dialectic_claim(core_claim)

    raw_thesis = re.sub(r"^\s*(THESIS|PRO)\s*[:\-–—]?\s*", "", raw_thesis, flags=re.IGNORECASE).strip()
    raw_antithesis = re.sub(
        r"^\s*(CRITIQUE|ANTITHESIS|CON)\s*[:\-–—]?\s*",
        "",
        raw_antithesis,
        flags=re.IGNORECASE,
    ).strip()

    def build_points(section_text: str) -> List[Dict[str, Any]]:
        if not section_text:
            return []
        out: List[Dict[str, Any]] = []
        for clause in _split_top_level_semicolons(section_text):
            point_text, refs = _extract_balanced_refs(clause)
            if point_text:
                out.append({
                    "point_text": point_text,
                    "references": refs,
                })
        return out

    return {
        "thesis_points": build_points(raw_thesis),
        "antithesis_points": build_points(raw_antithesis),
    }


def _serialize_edge_item(edge: IssueGraphEdgeModel) -> Dict[str, Any]:
    """Serializes an edge and always attaches structured `thesis_points` and `antithesis_points`."""
    try:
        base = GraphEdgeOut.model_validate(edge).model_dump(mode="json")
    except Exception:
        base = {
            "edge_id": str(getattr(edge, "edge_id", "")),
            "issue_slug": getattr(edge, "issue_slug", ""),
            "prid": getattr(edge, "prid", None),
            "publication": getattr(edge, "publication", None),
            "event_date": edge.event_date.isoformat() if getattr(edge, "event_date", None) else None,
            "perspective_stance": getattr(edge, "perspective_stance", None),
            "core_claim": getattr(edge, "core_claim", None),
            "legal_anchors": getattr(edge, "legal_anchors", None) or [],
            "prelims_event_facts": getattr(edge, "prelims_event_facts", None),
            "created_at": edge.created_at.isoformat() if getattr(edge, "created_at", None) else None,
        }

    parsed = parse_dialectic_sections(getattr(edge, "core_claim", None))
    base["thesis_points"] = parsed["thesis_points"]
    base["antithesis_points"] = parsed["antithesis_points"]
    return base


def _serialize_dossier_item(
    d: IssueDossierModel,
    hot_row: Optional[DossierHotScoreModel] = None,
) -> dict:
    """Safely extracts model fields and nested JSON structures matching Neon schema."""
    mains_data = d.mains_framework or {}
    mains_hook = (
        mains_data.get("introduction_hook")
        if isinstance(mains_data, dict)
        else None
    )

    factsheet_data = d.prelims_factsheet or {}
    raw_articles = (
        factsheet_data.get("constitutional_articles", [])
        if isinstance(factsheet_data, dict)
        else []
    )

    if isinstance(raw_articles, str):
        try:
            articles = json.loads(raw_articles)
        except Exception:
            articles = [raw_articles]
    elif isinstance(raw_articles, list):
        articles = raw_articles
    else:
        articles = []

    item = {
        "issue_id": str(d.issue_id),
        "issue_slug": d.issue_slug,
        "title": d.title,
        "status": d.status or "active",
        "article_count": d.article_count or 1,
        "canonical_summary": d.canonical_summary,
        "mains_hook": mains_hook,
        "constitutional_articles": articles,
        "last_updated_at": (
            d.last_updated_at.isoformat() if d.last_updated_at else None
        ),
    }

    if hot_row is not None:
        signals = hot_row.signals_json or {}
        fortnight = signals.get("fortnight") or {}
        item["hot_score"] = float(hot_row.hot_score) if hot_row.hot_score is not None else None
        item["is_hot"] = bool(hot_row.is_hot)
        item["hot_reason"] = hot_row.hot_reason
        item["period_key"] = fortnight.get("period_key")

    return item


def _serialize_hot_topic_item(
    score_row: DossierHotScoreModel,
    dossier: Optional[IssueDossierModel] = None,
) -> Dict[str, Any]:
    signals = score_row.signals_json or {}
    fortnight = signals.get("fortnight") or {}
    breakdown = signals.get("breakdown") or {}

    item: Dict[str, Any] = {
        "issue_slug": score_row.issue_slug,
        "hot_score": float(score_row.hot_score) if score_row.hot_score is not None else 0.0,
        "is_hot": bool(score_row.is_hot),
        "hot_reason": score_row.hot_reason,
        "model_version": score_row.model_version,
        "scored_at": score_row.scored_at.isoformat() if score_row.scored_at else None,
        "period_key": fortnight.get("period_key"),
        "rank": fortnight.get("rank"),
        "is_foreign_policy": bool(signals.get("is_foreign_policy", False)),
        "edge_count": signals.get("edge_count", 0),
        "prelims_statement_count": signals.get("prelims_statement_count", 0),
        "days_since_update": signals.get("days_since_update"),
        "score_breakdown": breakdown,
    }

    if dossier is not None:
        item.update(_serialize_dossier_item(dossier, score_row))
        item["chapter_name"] = dossier.chapter_name or "General Constitutional Issues"
    else:
        item["title"] = score_row.issue_slug
        item["chapter_name"] = "General Constitutional Issues"
        item["status"] = "active"

    return item


# ─────────────────────────────────────────────────────────────
# 1. HOMEPAGE HORIZONTAL CAROUSEL ENDPOINT
# ─────────────────────────────────────────────────────────────
@router.get("/updated-today", response_model=List[DossierSummaryItem])
def get_dossiers_updated_today(
    response: Response,
    limit: int = Query(10, ge=1, le=30),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """
    Returns dossiers that evolved today in IST.
    If 0 exist today, gracefully falls back to the top 5 most recently updated dossiers.
    """
    cache_key = f"dossiers:feed:updated-today:{limit}"
    start_time = time.perf_counter()

    if r_cache:
        try:
            cached_data = r_cache.get(cache_key)
            if cached_data:
                duration_ms = (time.perf_counter() - start_time) * 1000
                response.headers["Cache-Control"] = f"public, max-age={CACHE_TTL_TODAY}, s-maxage={CACHE_TTL_TODAY}, stale-while-revalidate=60"
                response.headers["X-Cache"] = "HIT"
                response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
                return json.loads(cached_data)
        except Exception as e:
            print(f"[!] Redis read error for {cache_key}: {e}")

    start_utc, end_utc = get_ist_today_utc_bounds()

    stmt = (
        select(IssueDossierModel)
        .where(
            IssueDossierModel.last_updated_at >= start_utc,
            IssueDossierModel.last_updated_at <= end_utc,
        )
        .order_by(desc(IssueDossierModel.last_updated_at))
        .limit(limit)
    )
    dossiers = db.scalars(stmt).all()

    is_fallback = False
    if not dossiers:
        is_fallback = True
        fallback_stmt = (
            select(IssueDossierModel)
            .order_by(desc(IssueDossierModel.last_updated_at))
            .limit(5)
        )
        dossiers = db.scalars(fallback_stmt).all()

    results = [_serialize_dossier_item(d) for d in dossiers]

    if r_cache:
        try:
            r_cache.setex(
                name=cache_key,
                time=CACHE_TTL_TODAY,
                value=json.dumps(results),
            )
        except Exception as e:
            print(f"[!] Redis write error for {cache_key}: {e}")

    duration_ms = (time.perf_counter() - start_time) * 1000
    response.headers["Cache-Control"] = f"public, max-age={CACHE_TTL_TODAY}, s-maxage={CACHE_TTL_TODAY}, stale-while-revalidate=60"
    response.headers["X-Cache"] = "MISS"
    response.headers["X-Fallback"] = str(is_fallback).lower()
    response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"

    return results


# ─────────────────────────────────────────────────────────────
# 1B. 2026 MONTH-WISE SUMMARY ENDPOINT (OCT–DEC 2026 ONLY)
# ─────────────────────────────────────────────────────────────
@router.get("/2026/months", summary="Get dossier counts for Oct–Dec 2026 (IST)")
def get_2026_months_summary(
    response: Response,
    status_filter: Optional[str] = Query(None, description="Optional status filter: active, closed, all"),
    include_empty: bool = Query(False, description="Set true to include Oct–Dec months with 0 dossiers"),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    normalized_status = (_empty_or_null_to_none(status_filter) or "all").lower()
    cache_key = f"dossiers:2026:months:{normalized_status}:empty={int(include_empty)}"

    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=120"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached)
        except Exception as e:
            print(f"[!] Redis read error for {cache_key}: {e}")

    start_2026_utc = datetime(2026, 10, 1, 0, 0, 0, tzinfo=IST).astimezone(UTC)
    end_2026_utc = datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=IST).astimezone(UTC)

    stmt = select(IssueDossierModel.last_updated_at).where(
        IssueDossierModel.last_updated_at.isnot(None),
        IssueDossierModel.last_updated_at >= start_2026_utc,
        IssueDossierModel.last_updated_at <= end_2026_utc,
    )

    if normalized_status != "all":
        if normalized_status in ["closed", "settled", "resolved"]:
            stmt = stmt.where(IssueDossierModel.status.in_(["closed", "settled", "resolved"]))
        else:
            stmt = stmt.where(IssueDossierModel.status == normalized_status)

    timestamps = db.scalars(stmt).all()
    month_counts = {m: 0 for m in range(10, 13)}
    for ts in timestamps:
        ist_dt = ts.astimezone(IST) if ts.tzinfo else ts.replace(tzinfo=UTC).astimezone(IST)
        if ist_dt.year == 2026 and ist_dt.month in month_counts:
            month_counts[ist_dt.month] += 1

    month_names = {
        10: "October",
        11: "November",
        12: "December",
    }
    payload = [
        {
            "year": 2026,
            "month": m,
            "label": month_names[m],
            "short_label": month_names[m][:3],
            "total_dossiers": month_counts[m],
        }
        for m in range(10, 13)
        if include_empty or month_counts[m] > 0
    ]

    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_2_HOURS, json.dumps(payload))
        except Exception as e:
            print(f"[!] Redis write error for {cache_key}: {e}")

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=120"
    response.headers["X-Cache"] = "MISS"
    return payload


# ─────────────────────────────────────────────────────────────
# 1C. CURATED HOT TOPICS ENDPOINT (dossier_hot_scores)
# ─────────────────────────────────────────────────────────────
@router.get("/hot-topics", summary="List curated UPSC hot topics from dossier_hot_scores")
def get_hot_topics(
    response: Response,
    period_key: Optional[str] = Query(None, description="Fortnight IST key, e.g. 2026-12-P2"),
    chapter_name: Optional[str] = Query(None, description="Optional chapter filter"),
    min_score: float = Query(0.0, ge=0.0, le=100.0),
    include_foreign_policy: bool = Query(True),
    include_dossiers: bool = Query(True, description="Attach dossier title/summary/articles"),
    limit: int = Query(50, ge=1, le=250),
    offset: int = Query(0, ge=0),
    refresh: bool = Query(False),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    start_time = time.perf_counter()
    cleaned_period = _empty_or_null_to_none(period_key)
    cleaned_chapter = _empty_or_null_to_none(chapter_name)
    norm_period = cleaned_period or "all"
    norm_chap = (cleaned_chapter or "all").lower()
    cache_key = (
        f"dossiers:hot:p={norm_period}:c={norm_chap}:min={min_score}:"
        f"fp={int(include_foreign_policy)}:d={int(include_dossiers)}:o={offset}:l={limit}"
    )

    if not refresh and r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                duration_ms = (time.perf_counter() - start_time) * 1000
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=120"
                response.headers["X-Cache"] = "HIT"
                response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
                return json.loads(cached)
        except Exception as e:
            print(f"[!] Redis read error for {cache_key}: {e}")

    stmt = (
        select(DossierHotScoreModel, IssueDossierModel)
        .join(IssueDossierModel, IssueDossierModel.issue_slug == DossierHotScoreModel.issue_slug)
        .where(
            DossierHotScoreModel.is_hot.is_(True),
            DossierHotScoreModel.hot_score >= min_score,
        )
    )

    if cleaned_period:
        stmt = stmt.where(
            DossierHotScoreModel.signals_json["fortnight"]["period_key"].as_string() == cleaned_period
        )

    if cleaned_chapter:
        stmt = stmt.where(IssueDossierModel.chapter_name.ilike(f"%{cleaned_chapter}%"))

    if not include_foreign_policy:
        stmt = stmt.where(
            or_(
                DossierHotScoreModel.signals_json["is_foreign_policy"].as_string().is_(None),
                DossierHotScoreModel.signals_json["is_foreign_policy"].as_string() != "true",
            )
        )

    total_matching = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0

    rows = db.execute(
        stmt.order_by(
            desc(DossierHotScoreModel.hot_score),
            desc(IssueDossierModel.last_updated_at),
        )
        .offset(offset)
        .limit(limit)
    ).all()

    items = [
        _serialize_hot_topic_item(score_row, dossier if include_dossiers else None)
        for score_row, dossier in rows
    ]

    available_periods = [
        p
        for p in db.scalars(
            select(DossierHotScoreModel.signals_json["fortnight"]["period_key"].as_string())
            .where(DossierHotScoreModel.is_hot.is_(True))
            .distinct()
        ).all()
        if p
    ]

    payload = {
        "total": total_matching,
        "offset": offset,
        "limit": limit,
        "active_period_key": cleaned_period,
        "available_periods": sorted(available_periods, reverse=True),
        "items": items,
    }

    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_2_HOURS, json.dumps(payload))
        except Exception as e:
            print(f"[!] Redis write error for {cache_key}: {e}")

    duration_ms = (time.perf_counter() - start_time) * 1000
    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=120"
    response.headers["X-Cache"] = "MISS"
    response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
    return payload


# ─────────────────────────────────────────────────────────────
# 2. BY-CHAPTER ENDPOINT (SUPPORTS 'hot', 'today', 'week', 'active', 'closed', year/month)
# ─────────────────────────────────────────────────────────────
@router.get("/by-chapter", response_model=List[ChapterDossierGroup])
def get_dossiers_grouped_by_chapter(
    response: Response,
    status_filter: Optional[str] = Query(
        None, description="Filter by status: 'hot', 'today', 'week', 'active', 'closed', 'settled', 'resolved', or None for all"
    ),
    year: Optional[str] = Query(None, description="Optional IST year filter (e.g. 2026)"),
    month: Optional[str] = Query(None, description="Optional IST month filter (1-12)"),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    start_time = time.perf_counter()
    parsed_year = _parse_bounded_int(year, "year", 2000, 2100)
    parsed_month = _parse_bounded_int(month, "month", 1, 12)

    cleaned_status = _empty_or_null_to_none(status_filter)
    normalized_status = (cleaned_status or "all").lower()
    year_key = str(parsed_year) if parsed_year is not None else "all"
    month_key = str(parsed_month) if parsed_month is not None else "all"
    cache_key = f"dossiers:by-chapter:{normalized_status}:y={year_key}:m={month_key}"
    ttl = CACHE_TTL_TODAY if normalized_status == "today" else CACHE_TTL_2_HOURS

    if r_cache:
        try:
            cached_data = r_cache.get(cache_key)
            if cached_data:
                duration_ms = (time.perf_counter() - start_time) * 1000
                response.headers["Cache-Control"] = f"public, max-age=300, s-maxage={ttl}, stale-while-revalidate=120"
                response.headers["X-Cache"] = "HIT"
                response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
                return json.loads(cached_data)
        except Exception as e:
            print(f"[!] Redis read error for {cache_key}: {e}")

    conditions = []

    if parsed_year is not None and parsed_month is not None:
        start_ist = datetime(parsed_year, parsed_month, 1, 0, 0, 0, tzinfo=IST)
        if parsed_month == 12:
            end_ist = datetime(parsed_year + 1, 1, 1, 0, 0, 0, tzinfo=IST) - timedelta(microseconds=1)
        else:
            end_ist = datetime(parsed_year, parsed_month + 1, 1, 0, 0, 0, tzinfo=IST) - timedelta(microseconds=1)
        conditions.extend([
            IssueDossierModel.last_updated_at >= start_ist.astimezone(UTC),
            IssueDossierModel.last_updated_at <= end_ist.astimezone(UTC),
        ])
    elif parsed_year is not None:
        start_ist = datetime(parsed_year, 1, 1, 0, 0, 0, tzinfo=IST)
        end_ist = datetime(parsed_year, 12, 31, 23, 59, 59, 999999, tzinfo=IST)
        conditions.extend([
            IssueDossierModel.last_updated_at >= start_ist.astimezone(UTC),
            IssueDossierModel.last_updated_at <= end_ist.astimezone(UTC),
        ])

    hot_scores_by_slug: Dict[str, DossierHotScoreModel] = {}
    if normalized_status == "hot":
        conditions.append(DossierHotScoreModel.is_hot.is_(True))
        rows = db.execute(
            select(IssueDossierModel, DossierHotScoreModel)
            .join(
                DossierHotScoreModel,
                DossierHotScoreModel.issue_slug == IssueDossierModel.issue_slug,
            )
            .where(*conditions)
            .order_by(
                IssueDossierModel.chapter_name.asc(),
                desc(DossierHotScoreModel.hot_score),
                desc(IssueDossierModel.last_updated_at),
            )
        ).all()
        dossiers = [d for d, _ in rows]
        hot_scores_by_slug = {h.issue_slug: h for _, h in rows}
    else:
        if normalized_status == "today":
            start_utc, end_utc = get_ist_today_utc_bounds()
            conditions.extend([
                IssueDossierModel.last_updated_at >= start_utc,
                IssueDossierModel.last_updated_at <= end_utc,
            ])
        elif normalized_status in ["week", "last_7_days", "weekly"]:
            now_utc = datetime.now(UTC)
            seven_days_ago_utc = now_utc - timedelta(days=7)
            conditions.append(IssueDossierModel.last_updated_at >= seven_days_ago_utc)
        elif normalized_status != "all":
            if normalized_status in ["closed", "settled", "resolved"]:
                conditions.append(
                    IssueDossierModel.status.in_(["closed", "settled", "resolved"])
                )
            else:
                conditions.append(IssueDossierModel.status == normalized_status)

        stmt = select(IssueDossierModel)
        if conditions:
            stmt = stmt.where(*conditions)
        stmt = stmt.order_by(
            IssueDossierModel.chapter_name.asc(),
            IssueDossierModel.last_updated_at.desc(),
        )
        dossiers = db.scalars(stmt).all()

    if not dossiers:
        duration_ms = (time.perf_counter() - start_time) * 1000
        response.headers["Cache-Control"] = "public, max-age=60"
        response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
        return []

    grouped_data = defaultdict(list)
    for d in dossiers:
        chapter = d.chapter_name or "General Constitutional Issues"
        grouped_data[chapter].append(
            _serialize_dossier_item(d, hot_scores_by_slug.get(d.issue_slug))
        )

    response_payload = [
        {
            "chapter_name": chap,
            "total_dossiers": len(items),
            "dossiers": items,
        }
        for chap, items in grouped_data.items()
    ]

    if r_cache:
        try:
            r_cache.setex(
                name=cache_key,
                time=ttl,
                value=json.dumps(response_payload),
            )
        except Exception as e:
            print(f"[!] Redis write error for {cache_key}: {e}")

    duration_ms = (time.perf_counter() - start_time) * 1000
    response.headers["Cache-Control"] = f"public, max-age=300, s-maxage={ttl}, stale-while-revalidate=120"
    response.headers["X-Cache"] = "MISS"
    response.headers["X-Response-Time"] = f"{duration_ms:.2f}ms"
    return response_payload


# ─────────────────────────────────────────────────────────────
# 3. OTHER ISSUE ENDPOINTS
# ─────────────────────────────────────────────────────────────
@router.get(
    "/",
    response_model=List[IssueDossierSummaryOut],
    summary="List all evolving constitutional dossiers",
)
def list_dossiers(
    response: Response,
    chapter_name: Optional[str] = Query(
        None, description="Filter by Laxmikanth chapter (e.g. 'Supreme Court')"
    ),
    status_filter: Optional[str] = Query(
        None, description="Filter by status: 'active', 'dormant', 'resolved'"
    ),
    search: Optional[str] = Query(
        None, description="Search keyword in title or summary"
    ),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """Returns a list of living topic dossiers ordered by latest update."""
    cleaned_chapter = _empty_or_null_to_none(chapter_name)
    cleaned_status = _empty_or_null_to_none(status_filter)
    cleaned_search = _empty_or_null_to_none(search)
    cache_key = f"dossiers:list:chap={cleaned_chapter or 'all'}:stat={cleaned_status or 'all'}:skip={skip}:lim={limit}"

    if not cleaned_search and r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=3600, stale-while-revalidate=120"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached)
        except Exception:
            pass

    stmt = select(IssueDossierModel)

    if cleaned_chapter:
        stmt = stmt.where(IssueDossierModel.chapter_name.ilike(f"%{cleaned_chapter}%"))

    if cleaned_status:
        stmt = stmt.where(IssueDossierModel.status == cleaned_status.lower())

    if cleaned_search:
        term = f"%{cleaned_search}%"
        stmt = stmt.where(
            or_(
                IssueDossierModel.title.ilike(term),
                IssueDossierModel.canonical_summary.ilike(term),
                IssueDossierModel.issue_slug.ilike(term),
            )
        )

    stmt = stmt.order_by(desc(IssueDossierModel.last_updated_at)).offset(skip).limit(limit)
    items = db.scalars(stmt).all()

    serialized = [IssueDossierSummaryOut.model_validate(i).model_dump(mode="json") for i in items]

    if not cleaned_search and r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_2_HOURS, json.dumps(serialized))
        except Exception:
            pass

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=3600, stale-while-revalidate=120"
    response.headers["X-Cache"] = "MISS"
    return serialized


@router.get(
    "/prelims/drills",
    response_model=List[PrelimsDrillItemOut],
    summary="Get recent Prelims True/False statements across all active dossiers",
)
def get_prelims_drills(
    response: Response,
    limit: int = Query(20, ge=1, le=50),
    chapter_name: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """Flattens recent edge prelims_statements into an interactive drill feed."""
    cleaned_chapter = _empty_or_null_to_none(chapter_name)
    cache_key = f"dossiers:drills:lim={limit}:chap={cleaned_chapter or 'all'}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=60"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached)
        except Exception:
            pass

    stmt = (
        select(IssueGraphEdgeModel, IssueDossierModel.title, IssueDossierModel.chapter_name)
        .join(IssueDossierModel, IssueGraphEdgeModel.issue_slug == IssueDossierModel.issue_slug)
        .where(IssueGraphEdgeModel.prelims_event_facts.isnot(None))
        .order_by(desc(IssueGraphEdgeModel.event_date), desc(IssueGraphEdgeModel.created_at))
    )

    if cleaned_chapter:
        stmt = stmt.where(IssueDossierModel.chapter_name.ilike(f"%{cleaned_chapter}%"))

    results = db.execute(stmt.limit(limit * 2)).all()

    drills = []
    for edge, title, chapter in results:
        facts = edge.prelims_event_facts or {}
        statements = facts.get("prelims_statements") or []
        for s in statements:
            if "statement" in s and s.get("statement"):
                item = PrelimsDrillItemOut(
                    issue_slug=edge.issue_slug,
                    dossier_title=title,
                    chapter_name=chapter,
                    publication=edge.publication,
                    event_date=edge.event_date,
                    statement=s.get("statement"),
                    is_correct=bool(s.get("is_correct")),
                    explanation=s.get("explanation", ""),
                    provisions_invoked=facts.get("provisions_invoked", []),
                )
                drills.append(item.model_dump(mode="json"))
            if len(drills) >= limit:
                break
        if len(drills) >= limit:
            break

    if r_cache:
        try:
            r_cache.setex(cache_key, 1800, json.dumps(drills))
        except Exception:
            pass

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=1800, stale-while-revalidate=60"
    response.headers["X-Cache"] = "MISS"
    return drills


@router.get(
    "/chapters/summary",
    summary="Get count of dossiers grouped by Laxmikanth chapter",
)
def get_chapters_summary(
    response: Response,
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """Provides high-level chapter statistics for category browsing."""
    cache_key = "dossiers:chapters:summary"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                response.headers["Cache-Control"] = "public, max-age=3600, s-maxage=86400, stale-while-revalidate=300"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached)
        except Exception:
            pass

    stmt = (
        select(
            IssueDossierModel.chapter_name,
            func.count(IssueDossierModel.issue_id).label("total_dossiers"),
            func.max(IssueDossierModel.last_updated_at).label("latest_update"),
        )
        .group_by(IssueDossierModel.chapter_name)
        .order_by(desc("total_dossiers"))
    )
    rows = db.execute(stmt).all()
    payload = [
        {
            "chapter_name": r.chapter_name,
            "total_dossiers": r.total_dossiers,
            "latest_update": r.latest_update.isoformat() if r.latest_update else None,
        }
        for r in rows
    ]

    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_DOSSIER, json.dumps(payload))
        except Exception:
            pass

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=300"
    response.headers["X-Cache"] = "MISS"
    return payload


@router.get(
    "/{issue_slug}",
    response_model=IssueDossierDetailOut,
    summary="Get complete topic dossier with chronological perspective matrix",
)
def get_dossier_detail(
    issue_slug: str,
    response: Response,
    refresh: bool = Query(False, description="Bypass Redis cache and rebuild payload"),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """Fetches master dossier and all connected edges with Redis + Cloudflare edge caching."""
    normalized_slug = issue_slug.strip().lower()
    cache_key = f"dossier:detail:{normalized_slug}"

    if not refresh and r_cache:
        try:
            cached_data = r_cache.get(cache_key)
            if cached_data:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=600"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached_data)
        except Exception as e:
            print(f"[!] Redis read error for {cache_key}: {e}")

    stmt = (
        select(IssueDossierModel)
        .where(IssueDossierModel.issue_slug == normalized_slug)
        .options(selectinload(IssueDossierModel.edges))
    )
    dossier = db.scalars(stmt).first()

    if not dossier:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Issue dossier '{issue_slug}' was not found.",
        )

    payload = IssueDossierDetailOut.model_validate(dossier).model_dump(mode="json")
    if isinstance(payload.get("edges"), list):
        sorted_edges = sorted(
            dossier.edges or [],
            key=lambda e: (e.event_date or datetime.min.date(), e.created_at or datetime.min),
        )
        payload["edges"] = [_serialize_edge_item(e) for e in sorted_edges]

    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_DOSSIER, json.dumps(payload))
        except Exception as e:
            print(f"[!] Redis write error for {cache_key}: {e}")

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=600"
    response.headers["X-Cache"] = "MISS"
    return payload


@router.get(
    "/{issue_slug}/timeline",
    response_model=List[GraphEdgeOut],
    summary="Get purely chronological perspective timeline",
)
def get_dossier_timeline(
    issue_slug: str,
    response: Response,
    refresh: bool = Query(False, description="Bypass Redis cache and rebuild payload"),
    db: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    """Lightweight endpoint returning sequential development steps and citations."""
    normalized_slug = issue_slug.strip().lower()
    cache_key = f"dossier:timeline:{normalized_slug}"

    if not refresh and r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=600"
                response.headers["X-Cache"] = "HIT"
                return json.loads(cached)
        except Exception:
            pass

    stmt = (
        select(IssueGraphEdgeModel)
        .where(IssueGraphEdgeModel.issue_slug == normalized_slug)
        .order_by(IssueGraphEdgeModel.event_date.asc(), IssueGraphEdgeModel.created_at.asc())
    )
    edges = db.scalars(stmt).all()

    if not edges:
        exists = db.scalar(
            select(IssueDossierModel.issue_id).where(
                IssueDossierModel.issue_slug == normalized_slug
            )
        )
        if not exists:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Issue dossier '{issue_slug}' was not found.",
            )

    payload = [_serialize_edge_item(e) for e in edges]
    if r_cache:
        try:
            r_cache.setex(cache_key, CACHE_TTL_DOSSIER, json.dumps(payload))
        except Exception:
            pass

    response.headers["Cache-Control"] = "public, max-age=300, s-maxage=86400, stale-while-revalidate=600"
    response.headers["X-Cache"] = "MISS"
    return payload


# ─────────────────────────────────────────────────────────────
# 4. INVALIDATION WEBHOOK / INTERNAL ADMIN ROUTE
# ─────────────────────────────────────────────────────────────
@router.post(
    "/{issue_slug}/purge-cache",
    summary="Purge Redis and Cloudflare edge cache when a dossier is updated",
    status_code=status.HTTP_200_OK,
)
def purge_dossier(
    issue_slug: str,
    r_cache=Depends(get_redis_cache),
):
    """Can be called directly by your daily news ingestion pipeline or admin bot."""
    invalidate_dossier_cache(issue_slug=issue_slug, r_cache=r_cache)
    return {
        "status": "purged",
        "issue_slug": issue_slug.strip().lower(),
        "timestamp": datetime.now(UTC).isoformat(),
    }