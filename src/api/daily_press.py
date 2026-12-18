import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import date as dt_date, datetime, timedelta, timezone
import html
import json
import os
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response
import httpx
from pydantic import BaseModel
from src.storage.minio_client import NewspaperStorage

router = APIRouter(prefix="/api/v1/daily-press", tags=["Daily Current Affairs"])
storage = NewspaperStorage()
load_dotenv()

IST = timezone(timedelta(hours=5, minutes=30))
DAILY_PRESS_PREFIX = "daily_press/"
CACHE_VERSION = "v2"

PUBLICATION_DISPLAY_MAP = {
    "indian_express": "INDIAN EXPRESS",
    "the_hindu": "THE HINDU",
}


def format_publication(pub: Optional[str]) -> str:
    if not pub:
        return ""
    cleaned = pub.strip().lower()
    return PUBLICATION_DISPLAY_MAP.get(cleaned, cleaned.replace("_", " ").upper())


def _today_yesterday_ist() -> tuple[str, str]:
    now_ist = datetime.now(IST).date()
    return now_ist.isoformat(), (now_ist - timedelta(days=1)).isoformat()


def _resolve_query_date(target_date: Optional[str], today_ist: str) -> str:
    if not target_date or not target_date.strip():
        return today_ist
    cleaned = target_date.strip()
    try:
        dt_date.fromisoformat(cleaned)
        return cleaned
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid target_date format. Expected YYYY-MM-DD.",
        )


def _classify_sub_category(note: Dict[str, Any]) -> str:
    raw_pub = (
        note.get("publication_raw")
        or note.get("publication")
        or ""
    ).strip().lower()

    if raw_pub in ("the_hindu", "the hindu"):
        return "the_hindu"
    if raw_pub in ("indian_express", "indian express"):
        return "indian_express"
    return "the_hindu"


def _notes_cache_key(query_date: str) -> str:
    return f"daily_press:{CACHE_VERSION}:notes:{query_date}"


def _note_cache_key(article_id: str) -> str:
    return f"daily_press:{CACHE_VERSION}:note:{article_id}"


def _cooldown_cache_key(query_date: str) -> str:
    return f"daily_press:{CACHE_VERSION}:alert_cooldown:telegram:{query_date}"


# ------------------------------------------------------------------------------
# Redis Cache Setup (with graceful in-memory fallback)
# ------------------------------------------------------------------------------
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
redis_client = None
CACHE_BACKEND = "memory"

try:
    import redis
    redis_client = redis.from_url(
        REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
    )
    redis_client.ping()
    CACHE_BACKEND = "redis"
except Exception:
    redis_client = None
    CACHE_BACKEND = "memory"

# (expires_at_or_None, data) where None means indefinite until explicit flush/eviction
_MEMORY_CACHE: Dict[str, tuple[Optional[float], Any]] = {}


def cache_exists(key: str) -> bool:
    if redis_client:
        try:
            return bool(redis_client.exists(key))
        except Exception:
            pass
    item = _MEMORY_CACHE.get(key)
    if not item:
        return False
    expires_at, _ = item
    if expires_at is not None and datetime.now().timestamp() >= expires_at:
        del _MEMORY_CACHE[key]
        return False
    return True


def get_cache(key: str) -> Optional[Any]:
    if redis_client:
        try:
            val = redis_client.get(key)
            return json.loads(val) if val else None
        except Exception:
            pass
    item = _MEMORY_CACHE.get(key)
    if item:
        expires_at, data = item
        if expires_at is None or datetime.now().timestamp() < expires_at:
            return data
        del _MEMORY_CACHE[key]
    return None


def set_cache(key: str, data: Any, ttl_seconds: Optional[int] = 1800) -> None:
    payload = json.dumps(data)
    if redis_client:
        try:
            if ttl_seconds is None:
                redis_client.set(key, payload)
            else:
                redis_client.setex(key, ttl_seconds, payload)
            return
        except Exception:
            pass
    expires_at = None if ttl_seconds is None else (datetime.now().timestamp() + ttl_seconds)
    _MEMORY_CACHE[key] = (expires_at, data)


def delete_cache_key(key: str) -> None:
    if redis_client:
        try:
            redis_client.delete(key)
        except Exception:
            pass
    _MEMORY_CACHE.pop(key, None)


def _ttl_policy_for_date(query_date: str) -> tuple[str, Optional[int]]:
    today_ist, yesterday_ist = _today_yesterday_ist()
    if query_date == today_ist:
        return "today_manual_plus_short_guard", 900
    if query_date == yesterday_ist:
        return "yesterday_indefinite", None
    return "historical_indefinite", None


# ------------------------------------------------------------------------------
# Shared HTTP Client (Keep-Alive Pool for Telegram Ops Bot)
# ------------------------------------------------------------------------------
_TELEGRAM_CLIENT: Optional[httpx.AsyncClient] = None
_TELEGRAM_CLIENT_LOCK = asyncio.Lock()


async def _get_telegram_client() -> httpx.AsyncClient:
    global _TELEGRAM_CLIENT
    if _TELEGRAM_CLIENT is None or _TELEGRAM_CLIENT.is_closed:
        async with _TELEGRAM_CLIENT_LOCK:
            if _TELEGRAM_CLIENT is None or _TELEGRAM_CLIENT.is_closed:
                _TELEGRAM_CLIENT = httpx.AsyncClient(
                    timeout=httpx.Timeout(connect=2.5, read=5.0, write=5.0, pool=2.5),
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20),
                )
    return _TELEGRAM_CLIENT


async def close_telegram_client() -> None:
    global _TELEGRAM_CLIENT
    if _TELEGRAM_CLIENT is not None and not _TELEGRAM_CLIENT.is_closed:
        await _TELEGRAM_CLIENT.aclose()
        _TELEGRAM_CLIENT = None


# ------------------------------------------------------------------------------
# Snapshot Builder (Parallel Storage Reads + Tiered Caching)
# ------------------------------------------------------------------------------
def _load_single_note(key: str) -> Optional[Dict[str, Any]]:
    note = storage.get_json(key)
    if not note or not isinstance(note, dict):
        return None
    raw_pub = note.get("publication", "")
    note["publication_raw"] = raw_pub
    note["publication"] = format_publication(raw_pub)
    note["sub_category"] = _classify_sub_category(note)
    return note


def _build_notes_snapshot_from_keys(query_date: str, note_keys: List[str]) -> Dict[str, Any]:
    loaded: List[Dict[str, Any]] = []
    sorted_keys = sorted(set(note_keys))

    if sorted_keys:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_load_single_note, sorted_keys))
        loaded = [n for n in results if n is not None]

    the_hindu_national: List[Dict[str, Any]] = []
    the_hindu_opinion: List[Dict[str, Any]] = []
    indian_express_articles: List[Dict[str, Any]] = []

    for note in loaded:
        raw_pub = note.get("publication_raw", "")
        cat = note.get("category", "")
        if raw_pub == "the_hindu" and cat == "national":
            the_hindu_national.append(note)
        elif raw_pub == "the_hindu":
            the_hindu_opinion.append(note)
        elif raw_pub == "indian_express":
            indian_express_articles.append(note)

    all_articles = the_hindu_national + the_hindu_opinion + indian_express_articles

    return {
        "status": "success",
        "date": query_date,
        "cache_version": CACHE_VERSION,
        "generated_at": datetime.now(IST).isoformat(),
        "counts": {
            "total": len(all_articles),
            "the_hindu_national": len(the_hindu_national),
            "the_hindu_opinion": len(the_hindu_opinion),
            "indian_express": len(indian_express_articles),
        },
        "sections": {
            "the_hindu_national": the_hindu_national,
            "the_hindu_opinion": the_hindu_opinion,
            "indian_express": indian_express_articles,
        },
        "articles": all_articles,
    }


def _rebuild_date_cache(query_date: str, *, force_indefinite: bool = False) -> Dict[str, Any]:
    date_prefix = f"{DAILY_PRESS_PREFIX}{query_date}/"
    objects = storage.list_objects(prefix=date_prefix) or []
    note_keys = [
        k for k in objects
        if f"/{query_date}/" in k and "/smart_notes/" in k and k.endswith(".json")
    ]

    if not note_keys:
        all_objects = storage.list_objects(prefix=DAILY_PRESS_PREFIX) or []
        note_keys = [
            k for k in all_objects
            if f"/{query_date}/" in k and "/smart_notes/" in k and k.endswith(".json")
        ]

    snapshot = _build_notes_snapshot_from_keys(query_date, note_keys)
    policy, ttl = _ttl_policy_for_date(query_date)
    effective_ttl = None if force_indefinite else ttl

    set_cache(_notes_cache_key(query_date), snapshot, ttl_seconds=effective_ttl)
    return {
        "date": query_date,
        "policy": "manual_indefinite" if force_indefinite else policy,
        "ttl_seconds": effective_ttl,
        "total_articles": snapshot["counts"]["total"],
    }


def _extract_dates_from_keys(keys: List[str]) -> List[str]:
    dates = set()
    for key in keys:
        if "/smart_notes/" not in key or not key.endswith(".json"):
            continue
        parts = key.split("/")
        for part in parts:
            if len(part) == 10 and part[4] == "-" and part[7] == "-":
                try:
                    dt_date.fromisoformat(part)
                    dates.add(part)
                except ValueError:
                    continue
    return sorted(dates, reverse=True)


_WARM_JOB_STATE: Dict[str, Any] = {
    "running": False,
    "last_run_at": None,
    "warmed_dates": [],
    "skipped_dates": [],
    "error": None,
}


def _run_historical_warm(include_yesterday: bool = False, overwrite: bool = False) -> None:
    _WARM_JOB_STATE["running"] = True
    _WARM_JOB_STATE["error"] = None
    warmed: List[str] = []
    skipped: List[str] = []
    try:
        today_ist, yesterday_ist = _today_yesterday_ist()
        all_objects = storage.list_objects(prefix=DAILY_PRESS_PREFIX) or []
        grouped: Dict[str, List[str]] = {}

        for key in all_objects:
            if "/smart_notes/" not in key or not key.endswith(".json"):
                continue
            for part in key.split("/"):
                if len(part) == 10 and part[4] == "-" and part[7] == "-":
                    try:
                        dt_date.fromisoformat(part)
                        grouped.setdefault(part, []).append(key)
                        break
                    except ValueError:
                        continue

        for d in sorted(grouped.keys(), reverse=True):
            if d == today_ist:
                skipped.append(d)
                continue
            if d == yesterday_ist and not include_yesterday:
                skipped.append(d)
                continue

            cache_key = _notes_cache_key(d)
            if not overwrite and cache_exists(cache_key):
                skipped.append(d)
                continue

            snapshot = _build_notes_snapshot_from_keys(d, grouped[d])
            set_cache(cache_key, snapshot, ttl_seconds=None)
            warmed.append(d)

        _WARM_JOB_STATE["warmed_dates"] = warmed
        _WARM_JOB_STATE["skipped_dates"] = skipped
        _WARM_JOB_STATE["last_run_at"] = datetime.now(IST).isoformat()
    except Exception as exc:
        _WARM_JOB_STATE["error"] = str(exc)
    finally:
        _WARM_JOB_STATE["running"] = False


# ------------------------------------------------------------------------------
# Backoffice Admin Review, Edit & Cache Control Endpoints
# ------------------------------------------------------------------------------

class AdminDailyPressUpdateRequest(BaseModel):
    object_key: str
    headline: Optional[str] = None
    chapter_name: Optional[str] = None
    issue_framing: Optional[str] = None
    backward_linkages: Optional[dict] = None
    thesis_affirmative: Optional[list] = None
    antithesis_critique: Optional[list] = None
    edge_case_and_unintended_consequences: Optional[str] = None
    prelims_edge_traps: Optional[list] = None
    mains_framework: Optional[dict] = None
    aspirant_blindspot: Optional[str] = None
    raw_json_override: Optional[dict] = None
    rebuild_date_cache: bool = True


@router.get("/admin/queue")
def get_daily_press_admin_queue(
    limit: int = Query(250, ge=1, le=500),
    publication: Optional[str] = Query(None, description="the_hindu, indian_express, or All"),
    target_date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format"),
) -> Dict[str, Any]:
    try:
        prefix = f"{DAILY_PRESS_PREFIX}{target_date.strip()}/" if target_date else DAILY_PRESS_PREFIX
        all_objects = storage.list_objects(prefix=prefix) or []
        note_keys = [
            k for k in all_objects
            if "/smart_notes/" in k and k.endswith(".json")
        ]

        if target_date:
            cleaned_date = target_date.strip()
            note_keys = [k for k in note_keys if f"/{cleaned_date}/" in k]

        if publication and publication.lower() != "all":
            note_keys = [k for k in note_keys if f"/{publication.lower()}/" in k]

        note_keys.sort(reverse=True)
        items = []

        for key in note_keys[:limit]:
            payload = storage.get_json(key)
            if not payload or not isinstance(payload, dict):
                continue

            headline = (
                payload.get("headline")
                or payload.get("title")
                or key.split("/")[-1].replace(".json", "")
            )

            items.append({
                "object_key": key,
                "filename": key.split("/")[-1],
                "article_id": payload.get("article_id", ""),
                "headline": headline,
                "title": payload.get("title", ""),
                "publication": payload.get("publication", "National Press"),
                "category": payload.get("category", "Current Affairs"),
                "chapter_name": payload.get("chapter_name", "Constitutional Framework"),
                "article_date": payload.get("article_date") or payload.get("published_date") or "",
                "url": payload.get("url", ""),
            })

        return {
            "status": "success",
            "total": len(items),
            "items": items,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to scan press notes: {str(e)}")


@router.get("/admin/detail")
def get_daily_press_admin_detail(
    object_key: str = Query(..., description="Storage object key"),
) -> Dict[str, Any]:
    try:
        data = storage.get_json(object_key)
        if not isinstance(data, dict):
            raise HTTPException(status_code=404, detail="Smart note not found in storage")

        raw_traps = data.get("prelims_edge_traps") or []
        normalized_traps = []
        for t in raw_traps:
            if isinstance(t, dict):
                normalized_traps.append({
                    "statement": t.get("statement", ""),
                    "is_correct": bool(t.get("is_correct", False)),
                    "trap_mechanism": t.get("trap_mechanism", "Conceptual Distractor"),
                    "explanation": t.get("explanation", ""),
                })
            else:
                normalized_traps.append({
                    "statement": str(t),
                    "is_correct": False,
                    "trap_mechanism": "Conceptual Distractor",
                    "explanation": "",
                })
        data["prelims_edge_traps"] = normalized_traps

        return {
            "status": "success",
            "object_key": object_key,
            "data": data,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/admin/save")
def save_daily_press_admin_note(payload: AdminDailyPressUpdateRequest) -> Dict[str, Any]:
    try:
        current_data: Dict[str, Any] = {}
        try:
            existing = storage.get_json(payload.object_key)
            if isinstance(existing, dict):
                current_data = existing
        except Exception:
            current_data = {}

        if payload.raw_json_override:
            updated_data = payload.raw_json_override
        else:
            updated_data = dict(current_data)
            if payload.headline is not None:
                updated_data["headline"] = payload.headline.strip()
            if payload.chapter_name is not None:
                updated_data["chapter_name"] = payload.chapter_name.strip()
            if payload.issue_framing is not None:
                updated_data["issue_framing"] = payload.issue_framing.strip()
            if payload.backward_linkages is not None:
                updated_data["backward_linkages"] = payload.backward_linkages
            if payload.thesis_affirmative is not None:
                updated_data["thesis_affirmative"] = payload.thesis_affirmative
            if payload.antithesis_critique is not None:
                updated_data["antithesis_critique"] = payload.antithesis_critique
            if payload.edge_case_and_unintended_consequences is not None:
                updated_data["edge_case_and_unintended_consequences"] = payload.edge_case_and_unintended_consequences.strip()
            if payload.prelims_edge_traps is not None:
                updated_data["prelims_edge_traps"] = payload.prelims_edge_traps
            if payload.mains_framework is not None:
                updated_data["mains_framework"] = payload.mains_framework
            if payload.aspirant_blindspot is not None:
                updated_data["aspirant_blindspot"] = payload.aspirant_blindspot.strip()

        updated_data["last_manually_edited_at"] = datetime.now(IST).isoformat()
        storage.put_json(payload.object_key, updated_data)

        art_date = updated_data.get("article_date")
        art_id = updated_data.get("article_id")
        if art_id:
            delete_cache_key(_note_cache_key(str(art_id)))

        rebuild_info = None
        if art_date:
            cleaned_date = str(art_date).strip()
            delete_cache_key(_notes_cache_key(cleaned_date))
            if payload.rebuild_date_cache:
                rebuild_info = _rebuild_date_cache(cleaned_date)

        return {
            "status": "success",
            "message": "Smart note persisted; targeted cache updated.",
            "object_key": payload.object_key,
            "cache_rebuild": rebuild_info,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to persist smart note: {str(e)}")


@router.get("/admin/cache/status")
def get_daily_press_cache_status(
    target_date: Optional[str] = Query(None, description="Optional date to inspect in YYYY-MM-DD"),
) -> Dict[str, Any]:
    today_ist, yesterday_ist = _today_yesterday_ist()
    inspected_date = _resolve_query_date(target_date, today_ist) if target_date else None

    def _date_summary(d: str) -> Dict[str, Any]:
        key = _notes_cache_key(d)
        cached = get_cache(key)
        cooldown = get_cache(_cooldown_cache_key(d))
        return {
            "date": d,
            "cached": cached is not None,
            "article_count": cached.get("counts", {}).get("total", 0) if isinstance(cached, dict) else 0,
            "generated_at": cached.get("generated_at") if isinstance(cached, dict) else None,
            "alert_cooldown_active": bool(cooldown),
        }

    return {
        "status": "success",
        "backend": CACHE_BACKEND,
        "cache_version": CACHE_VERSION,
        "today": _date_summary(today_ist),
        "yesterday": _date_summary(yesterday_ist),
        "inspected": _date_summary(inspected_date) if inspected_date else None,
        "warm_job": _WARM_JOB_STATE,
    }


@router.post("/admin/cache/rebuild")
async def rebuild_daily_press_cache(
    target_date: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to today IST"),
    indefinite: bool = Query(False, description="Store with no TTL until explicitly flushed"),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(target_date, today_ist)
    info = await asyncio.to_thread(_rebuild_date_cache, query_date, force_indefinite=indefinite)
    return {
        "status": "rebuilt",
        "cache_version": CACHE_VERSION,
        **info,
    }


@router.delete("/admin/cache/date")
def flush_daily_press_date_cache(
    target_date: str = Query(..., description="Date in YYYY-MM-DD format"),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(target_date, today_ist)
    key = _notes_cache_key(query_date)
    delete_cache_key(key)
    return {
        "status": "flushed",
        "date": query_date,
        "key": key,
    }


@router.post("/admin/cache/warm-historical")
def warm_historical_daily_press_cache(
    background_tasks: BackgroundTasks,
    include_yesterday: bool = Query(False, description="Also warm yesterday with indefinite TTL"),
    overwrite: bool = Query(False, description="Overwrite already-cached dates"),
) -> Dict[str, Any]:
    if _WARM_JOB_STATE["running"]:
        return {
            "status": "already_running",
            "warm_job": _WARM_JOB_STATE,
        }
    background_tasks.add_task(_run_historical_warm, include_yesterday, overwrite)
    return {
        "status": "started",
        "include_yesterday": include_yesterday,
        "overwrite": overwrite,
    }


@router.delete("/admin/alerts/cooldown")
def clear_missing_alert_cooldown(
    target_date: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to today IST"),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(target_date, today_ist)
    key = _cooldown_cache_key(query_date)
    delete_cache_key(key)
    return {"status": "cleared", "date": query_date, "key": key}


# ------------------------------------------------------------------------------
# Public Routes
# ------------------------------------------------------------------------------

@router.get("/notes")
async def get_daily_smart_notes(
    response: Response,
    target_date: Optional[str] = Query(
        None,
        description="Date in YYYY-MM-DD format (e.g. 2026-10-12). Defaults to today IST.",
    ),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(target_date, today_ist)
    cache_key = _notes_cache_key(query_date)

    cached_data = get_cache(cache_key)
    if isinstance(cached_data, dict):
        response.headers["Cache-Control"] = "public, max-age=300"
        response.headers["X-Cache"] = "HIT"
        return cached_data

    rebuild_info = await asyncio.to_thread(_rebuild_date_cache, query_date, force_indefinite=False)
    result = get_cache(cache_key) or {
        "status": "success",
        "date": query_date,
        "counts": {"total": 0, "the_hindu_national": 0, "the_hindu_opinion": 0, "indian_express": 0},
        "sections": {"the_hindu_national": [], "the_hindu_opinion": [], "indian_express": []},
        "articles": [],
    }
    ttl = rebuild_info["ttl_seconds"] or 86400
    response.headers["Cache-Control"] = f"public, max-age={ttl}"
    response.headers["X-Cache"] = "MISS"
    return result


@router.get("/notes/{article_id}")
def get_single_daily_note(
    article_id: str,
    response: Response,
) -> Dict[str, Any]:
    cache_key = _note_cache_key(article_id)

    cached_note = get_cache(cache_key)
    if cached_note:
        response.headers["Cache-Control"] = "public, max-age=86400"
        response.headers["X-Cache"] = "HIT"
        return cached_note

    all_objects = storage.list_objects(prefix=DAILY_PRESS_PREFIX) or []
    target_file = f"smart_notes_{article_id}.json"

    for key in all_objects:
        if key.endswith(target_file) and "/smart_notes/" in key:
            payload = storage.get_json(key)
            if payload and isinstance(payload, dict):
                raw_pub = payload.get("publication", "")
                payload["publication_raw"] = raw_pub
                payload["publication"] = format_publication(raw_pub)
                payload["sub_category"] = _classify_sub_category(payload)

                result = {"status": "success", "note": payload}
                set_cache(cache_key, result, ttl_seconds=None)
                response.headers["Cache-Control"] = "public, max-age=86400"
                response.headers["X-Cache"] = "MISS"
                return result

    raise HTTPException(
        status_code=404,
        detail=f"Smart note for article_id '{article_id}' not found.",
    )


# ------------------------------------------------------------------------------
# Telegram Escalation Endpoints (Dedicated Ops Bot)
# ------------------------------------------------------------------------------

TELEGRAM_ALERT_BOT_TOKEN = os.getenv("TELEGRAM_ALERT_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_CHAT_ID = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()
TELEGRAM_ALERT_COOLDOWN_SEC = int(os.getenv("TELEGRAM_ALERT_COOLDOWN_SEC", "1800"))


class MissingCurrentAffairsAlertRequest(BaseModel):
    target_date: Optional[str] = None
    source: str = "daily_polity_intelligence"
    platform: Optional[str] = None
    app_version: Optional[str] = None
    user_ref: Optional[str] = None
    notes: Optional[str] = None


async def _send_telegram_message(text: str) -> Dict[str, Any]:
    if not TELEGRAM_ALERT_BOT_TOKEN or not TELEGRAM_ADMIN_CHAT_ID:
        raise HTTPException(
            status_code=503,
            detail="Telegram alert service is not configured (missing TELEGRAM_ALERT_BOT_TOKEN or TELEGRAM_ADMIN_CHAT_ID).",
        )

    url = f"https://api.telegram.org/bot{TELEGRAM_ALERT_BOT_TOKEN}/sendMessage"
    try:
        client = await _get_telegram_client()
        resp = await client.post(
            url,
            json={
                "chat_id": TELEGRAM_ADMIN_CHAT_ID,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Telegram delivery failed: {exc}",
        ) from exc

    if resp.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Telegram API error ({resp.status_code}): {resp.text[:300]}",
        )
    data = resp.json()
    if not data.get("ok"):
        raise HTTPException(
            status_code=502,
            detail=f"Telegram delivery rejected: {data.get('description', 'unknown error')}",
        )
    return data.get("result") or {}


@router.get("/alerts/missing/status")
def get_missing_current_affairs_alert_status(
    target_date: Optional[str] = Query(None, description="Date in YYYY-MM-DD format. Defaults to today IST."),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(target_date, today_ist)
    state = get_cache(_cooldown_cache_key(query_date))

    return {
        "status": "success",
        "date": query_date,
        "channel": "telegram",
        "configured": bool(TELEGRAM_ALERT_BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID),
        "cooldown_active": bool(state),
        "alert": state,
    }


@router.post("/alerts/missing/telegram")
async def notify_missing_current_affairs_telegram(
    payload: MissingCurrentAffairsAlertRequest,
    force: bool = Query(False, description="Bypass deduplication cooldown for manual ops testing."),
) -> Dict[str, Any]:
    today_ist, _ = _today_yesterday_ist()
    query_date = _resolve_query_date(payload.target_date, today_ist)

    cooldown_key = _cooldown_cache_key(query_date)
    cached_alert = get_cache(cooldown_key)
    if cached_alert and not force:
        return {
            "status": "already_reported",
            "channel": "telegram",
            "date": query_date,
            "message": "An alert for this date was already dispatched recently.",
            "alert": cached_alert,
        }

    triggered_at = datetime.now(IST).isoformat()
    safe_source = html.escape((payload.source or "daily_polity_intelligence").strip())
    safe_platform = html.escape((payload.platform or "unknown").strip())
    safe_version = html.escape((payload.app_version or "n/a").strip())
    safe_user = html.escape((payload.user_ref or "anonymous").strip())

    lines = [
        "<b>POLITY MENTOR • OPS ESCALATION</b>",
        "<b>Event:</b> Daily Current Affairs Not Yet Updated",
        f"<b>Target Date (IST):</b> <code>{html.escape(query_date)}</code>",
        f"<b>Source:</b> <code>{safe_source}</code>",
        f"<b>Client:</b> <code>{safe_platform}</code> (v<code>{safe_version}</code>)",
        f"<b>Reporter Ref:</b> <code>{safe_user}</code>",
        f"<b>Triggered At:</b> <code>{html.escape(triggered_at)}</code>",
    ]
    if payload.notes and payload.notes.strip():
        lines.append(f"<b>Notes:</b> {html.escape(payload.notes.strip()[:240])}")

    tg_result = await _send_telegram_message("\n".join(lines))

    alert_record = {
        "date": query_date,
        "channel": "telegram",
        "source": (payload.source or "daily_polity_intelligence").strip(),
        "triggered_at": triggered_at,
        "telegram_message_id": tg_result.get("message_id"),
    }
    set_cache(cooldown_key, alert_record, ttl_seconds=TELEGRAM_ALERT_COOLDOWN_SEC)

    return {
        "status": "sent",
        "channel": "telegram",
        "date": query_date,
        "cooldown_seconds": TELEGRAM_ALERT_COOLDOWN_SEC,
        "message": "Telegram escalation dispatched to the editorial team.",
        "alert": alert_record,
    }