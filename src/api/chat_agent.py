# src/api/routes/chat_agent.py
import json
import re
from datetime import datetime, timedelta, timezone
import os
from typing import List, Dict, Any, Optional, Tuple
from openai import OpenAI

from fastapi import APIRouter, HTTPException, Depends, status
from pydantic import BaseModel, Field
from sqlalchemy import select, or_, func
from sqlalchemy.orm import Session

from src.database.session import get_db
from src.database.models import (
    User,
    ConstitutionalArticleModel,
    IssueDossierModel,
    IssueGraphEdgeModel,
    PrelimsPYQModel,
    DailyChallengeQuestionModel,
)
from src.storage.minio_client import NewspaperStorage
from src.storage.redis_cache import get_redis_cache

try:
    from google import genai
    _GENAI_AVAILABLE = True
except Exception:
    genai = None
    _GENAI_AVAILABLE = False

router = APIRouter(prefix="/api/v1/agent", tags=["AI Constitutional & Platform Concierge"])

IST = timezone(timedelta(hours=5, minutes=30))
storage = NewspaperStorage()

# ------------------------------------------------------------------------------
# Gemini Free-Tier / Multi-Provider Client Helper (OpenAI-Compatible Endpoint)
# ------------------------------------------------------------------------------

GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
GEMINI_MODELS = [
    os.getenv("GEMINI_MODEL", "gemini-3.8-flash"),
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
]
DECISION_MODEL = os.getenv("GEMINI_DECISION_MODEL", "gemini-decision-2")
ROUTER_CACHE_TTL = 86400  # 24h


def _get_gemini_api_keys() -> List[str]:
    keys: List[str] = []
    for env_var in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GEMINI_API_KEYS"):
        raw = os.getenv(env_var, "")
        for part in re.split(r"[,\n]+", raw):
            k = part.strip()
            if k and k not in keys:
                keys.append(k)
    return keys


class _GeminiFallbackPool:
    """Rotates across configured Gemini API keys and Gemini models on quota/rate errors."""

    def __init__(self):
        self._keys = _get_gemini_api_keys()
        self._key_idx = 0

    @property
    def available(self) -> bool:
        return len(self._keys) > 0

    def _client_for_key(self, api_key: str) -> OpenAI:
        return OpenAI(api_key=api_key, base_url=GEMINI_OPENAI_BASE_URL, timeout=20.0)

    def current_key(self) -> Optional[str]:
        if not self._keys:
            return None
        return self._keys[self._key_idx % len(self._keys)]

    def execute_chat(self, build_kwargs_fn):
        if not self._keys:
            raise RuntimeError("No GEMINI_API_KEY / GOOGLE_API_KEY configured.")

        last_err: Optional[Exception] = None
        num_keys = len(self._keys)
        for k_offset in range(num_keys):
            idx = (self._key_idx + k_offset) % num_keys
            api_key = self._keys[idx]
            client = self._client_for_key(api_key)

            for model_slug in GEMINI_MODELS:
                try:
                    kwargs = build_kwargs_fn(model_slug)
                    resp = client.chat.completions.create(**kwargs)
                    self._key_idx = idx
                    return resp
                except TypeError:
                    kwargs = build_kwargs_fn(model_slug)
                    kwargs.pop("reasoning_effort", None)
                    try:
                        resp = client.chat.completions.create(**kwargs)
                        self._key_idx = idx
                        return resp
                    except Exception as inner_err:
                        last_err = inner_err
                except Exception as err:
                    last_err = err
                    err_s = str(err).lower()
                    if "model" in err_s and ("not found" in err_s or "invalid" in err_s or "deprecated" in err_s):
                        continue
                    if "429" in err_s or "quota" in err_s or "resource_exhausted" in err_s:
                        continue
        raise last_err if last_err else RuntimeError("Gemini request failed.")


gemini_pool = _GeminiFallbackPool()


def _invoke_gemini_chat(gemini_kwargs_builder):
    """Executes chat completions exclusively via the Gemini pool."""
    if gemini_pool.available:
        return gemini_pool.execute_chat(gemini_kwargs_builder)
    raise RuntimeError("No active Gemini API keys available (set GEMINI_API_KEY or GOOGLE_API_KEY).")


TOOL_CACHE_TTL = 7200

PAID_TIERS = {"PRO_MONTHLY", "PRO_6_MONTHS", "PRO_ANNUAL"}
FREE_CHAT_DAILY_LIMIT = 3
_MEMORY_DAILY_COUNTERS: Dict[str, int] = {}

OUT_OF_SCOPE_RESPONSE = (
    "OUT OF SCOPE • UPSC CSE GS-II ONLY\n\n"
    "I am the Polity Mentor Concierge, strictly restricted to UPSC Civil Services General Studies Paper-II "
    "(Indian Constitution, Polity, Governance, Social Justice, and International Relations) and Polity Mentor platform guidance.\n\n"
    "Please ask a question related to Constitutional Articles, Supreme Court doctrines, Parliament, Federalism, "
    "Governance mechanisms, International Relations, or UPSC Prelims/Mains GS-II preparation."
)

# ------------------------------------------------------------------------------
# Reference Grounding Constants (Preamble, Union List, State List, Concurrent List)
# ------------------------------------------------------------------------------
PREAMBLE_REFERENCE_DATA: Dict[str, Any] = {
    "enacted_date": "26 November 1949",
    "commencement_date": "26 January 1950",
    "objectives_resolution_date": "13 December 1946 (Jawaharlal Nehru)",
    "42nd_amendment_1976_additions": ["SOCIALIST", "SECULAR", "INTEGRITY"],
    "values_and_ideals": {
        "sovereign_socialist_secular_democratic_republic": "Nature of Indian Polity",
        "justice": "Social, Economic, and Political (echoed in DPSP, Part IV)",
        "liberty": "Of thought, expression, belief, faith, and worship (linked to Articles 19 and 25-28)",
        "equality": "Of status and of opportunity (linked to Articles 14-18)",
        "fraternity": "Assuring the dignity of the individual and the unity and integrity of the Nation (linked to Article 51A(e) and Article 21 dignity jurisprudence)",
    },
    "judicial_milestones": [
        "Berubari Union Case (1960): Preamble not an integral part of the Constitution, though an aid to interpretation where terms are ambiguous.",
        "Kesavananda Bharati v. State of Kerala (1973): Preamble IS an integral part of the Constitution and amendable under Article 368 subject to the BASIC STRUCTURE doctrine.",
        "S.R. Bommai v. Union of India (1994): Secularism affirmed as a core pillar of the Basic Structure.",
        "Francis Coralie Mullin v. Administrator, Union Territory of Delhi (1981): Right to life under Article 21 encompasses human dignity.",
    ],
    "key_rules": [
        "Preamble is neither a source of substantive power to legislature/executive nor a prohibition/limitation upon those powers.",
        "Not directly enforceable in a court of law.",
        "Law Commission Report No. 255 was submitted in 2015 (Electoral Reforms), NOT 2022.",
        "Protection of Civil Rights Act, 1955 enforces Article 17.",
    ],
}

SEVENTH_SCHEDULE_REFERENCE_DATA: Dict[str, Any] = {
    "article_246_clauses": {
        "246(1)": "Union List (List I) — exclusive power of Parliament",
        "246(2)": "Concurrent List (List III) — power of Parliament and (subject to 246(1)) State Legislatures",
        "246(3)": "State List (List II) — exclusive power of State Legislatures (subject to 246(1) and 246(2))",
    },
    "union_list_entries": {
        "Entry 1": "Defence of India and every part thereof including preparation for defence and all such acts as may be conducive in times of war to its prosecution and after its termination to effective demobilisation.",
        "Entry 10": "Foreign affairs; all matters which bring the Union into relation with any foreign country.",
        "Entry 11": "Diplomatic, consular and trade representation.",
        "Entry 14": "Entering into treaties and agreements with foreign countries and implementing of treaties, agreements and conventions with foreign countries.",
    },
    "state_list_entries": {
        "Entry 1": "Public order (but not including the use of any naval, military or air force or any other armed force of the Union or of any other armed forces subject to the control of the Union or of any contingent or unit thereof in aid of the civil power).",
        "Entry 2": "Police (including railway and village police) subject to the provisions of entry 2A of List I.",
        "Entry 18": "Land, that is to say, rights in or over land, land tenures including the relation of landlord and tenant, and the collection of rents; transfer and alienation of agricultural land; land improvement and agricultural loans; colonization.",
    },
    "concurrent_list_entries": {
        "Entry 14": "Contempt of court, but not including contempt of the Supreme Court.",
    },
    "related_articles_and_statutes": {
        "Article 2": "Strictly for admission or establishment of new States (NOT foreign treaties or international relations).",
        "Article 51": "Promotion of international peace and security (clause (a)) and fostering respect for international law and treaty obligations (clause (c)) — NO Article 51(g).",
        "Article 73": "Extent of executive power of the Union.",
        "Article 253": "Legislation for giving effect to international agreements.",
        "Article 165": "Advocate-General for the State.",
        "Article 215": "High Courts to be courts of record with power to punish for contempt of itself.",
        "Contempt of Courts Act, 1971": "Section 2(b) defines civil contempt; Section 12 governs punishment (NOT Section 10).",
        "Defence Procurement": "Governed by the Defence Acquisition Procedure (DAP) and Defence Production Policy.",
    },
}

CURRENT_AFFAIRS_REFERENCE_DATA: Dict[str, Any] = {
    "union_territories_and_articles": {
        "Article 239": "Administration of Union Territories by the President acting, to such extent as he thinks fit, through an Administrator appointed by him.",
        "Article 239A": "Inserted by the 14th Constitutional Amendment Act, 1962; enables Parliament by law to create a body to function as a Legislature or a Council of Ministers (or both) for certain Union Territories (originally Puducherry; also applied to Jammu & Kashmir under the J&K Reorganisation Act, 2019).",
        "Article 239AA": "Special provisions with respect to Delhi (National Capital Territory of Delhi), inserted by the 69th Constitutional Amendment Act, 1991.",
        "Article 371 series": "Articles 371 to 371J (Part XXI) provide special provisions for specific States (such as Nagaland under 371A, Mizoram under 371G, Arunachal Pradesh under 371H), NOT Union Territories; there is no 'Chapter K' under Article 371.",
    },
    "legislative_lists_and_repugnancy": {
        "Article 246": "Distributes legislative subjects across Union List (List I), State List (List II), and Concurrent List (List III); avoid ranking them as a simplistic 'Union List > Concurrent List > State List' chain.",
        "Article 254": "Governs inconsistency/repugnancy between laws made by Parliament and laws made by State Legislatures on matters in the Concurrent List.",
    },
    "law_commission_reports_reference": {
        "Report No. 255 (2015)": "Electoral Reforms.",
        "Report No. 279 (2023)": "Usage of the Law of Sedition (Section 124A IPC).",
        "Report No. 285 (2024)": "The Law of Criminal Defamation.",
    },
}


# ------------------------------------------------------------------------------
# 0. Subscription Entitlement & Daily Mentor Quota Helpers
# ------------------------------------------------------------------------------
def is_paid_pro_user(session: Session, identifier: Optional[str]) -> bool:
    """Returns True only if the user has an active paid tier and non-expired period."""
    if not identifier:
        return False

    clean_id = identifier.strip()
    if not clean_id:
        return False

    user = (
        session.execute(select(User).where(User.firebase_uid == clean_id))
        .scalars()
        .first()
    )
    if not user:
        return False

    now_utc = datetime.now(timezone.utc)
    period_end = user.current_period_end
    if period_end is not None and period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)

    has_active_window = period_end is not None and period_end > now_utc
    is_paid_tier = (user.subscription_tier or "").upper() in PAID_TIERS
    is_active_status = (user.subscription_status or "").upper() == "ACTIVE"
    return bool(is_paid_tier and is_active_status and has_active_window)


def get_current_quota_snapshot(
    is_pro: bool,
    identifier: Optional[str],
    r_cache=None,
) -> Dict[str, Optional[int]]:
    """Reads current daily quota usage WITHOUT incrementing or consuming a chat credit."""
    if is_pro:
        return {
            "used_today": None,
            "remaining_today": None,
            "daily_limit": None,
        }

    actor_key = (identifier or "anonymous").strip()
    now_ist = datetime.now(IST)
    day_str = now_ist.strftime("%Y-%m-%d")
    redis_key = f"quota:mentor_chat:{day_str}:{actor_key}"

    current_count = 0
    if r_cache is not None:
        try:
            val = r_cache.get(redis_key)
            current_count = int(val) if val is not None else 0
        except Exception:
            mem_key = f"{day_str}:{actor_key}"
            current_count = _MEMORY_DAILY_COUNTERS.get(mem_key, 0)
    else:
        mem_key = f"{day_str}:{actor_key}"
        current_count = _MEMORY_DAILY_COUNTERS.get(mem_key, 0)

    return {
        "used_today": min(current_count, FREE_CHAT_DAILY_LIMIT),
        "remaining_today": max(0, FREE_CHAT_DAILY_LIMIT - current_count),
        "daily_limit": FREE_CHAT_DAILY_LIMIT,
    }


def enforce_daily_chat_quota(
    is_pro: bool,
    identifier: Optional[str],
    r_cache=None,
) -> Dict[str, Optional[int]]:
    """Enforces 3 questions/day (IST) for normal users; unlimited for paid Pro users."""
    if is_pro:
        return {
            "used_today": None,
            "remaining_today": None,
            "daily_limit": None,
        }

    actor_key = (identifier or "anonymous").strip()
    now_ist = datetime.now(IST)
    day_str = now_ist.strftime("%Y-%m-%d")
    redis_key = f"quota:mentor_chat:{day_str}:{actor_key}"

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
                    f"Normal users can ask up to {FREE_CHAT_DAILY_LIMIT} Mentor Chatbot questions per day "
                    "(platform-related questions are exempted). Upgrade to Polity Mentor Pro for unlimited questions."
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


# ------------------------------------------------------------------------------
# 1. Text Sanitization & Deterministic Accuracy Sanity Gate
# ------------------------------------------------------------------------------
def clean_plain_text(text: str) -> str:
    """
    Strips markdown asterisks (**bold**, *italics*), headers, and code fences,
    returning pure plain text for mobile chat rendering.
    """
    if not text:
        return ""
    cleaned = re.sub(r"^[ \t]*#{1,6}\s*", "", text, flags=re.MULTILINE)
    cleaned = re.sub(r"\*\*(.*?)\*\*", r"\1", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"__(.*?)__", r"\1", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"\*(.*?)\*", r"\1", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"(?<!\w)_(.*?)_(?!\w)", r"\1", cleaned, flags=re.DOTALL)
    cleaned = cleaned.replace("**", "").replace("*", "").replace("`", "")
    cleaned = re.sub(r"(?im)^[ \t]*end of response\.?[ \t]*$", "", cleaned).strip()
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    lines = cleaned.splitlines()
    if lines and re.match(r"^[ \t]*[•▪◆➤\-]+[ \t]*[A-Za-z0-9_]+:?$", lines[-1]):
        lines.pop()
        cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    cleaned = re.sub(r"[\s\-–—]+$", "", cleaned).strip()
    return cleaned.strip()


def apply_accuracy_sanity_gate(text: str) -> str:
    """
    Post-generation deterministic sanity gate that catches and corrects
    known high-risk constitutional, statutory, and citation slips before
    returning the response to the user.
    """
    if not text:
        return ""
    fixed = text
    fixed = re.sub(r"\bArticle\s+51\s*\(g\)", "Article 51(a) and 51(c)", fixed, flags=re.IGNORECASE)
    fixed = re.sub(r"\bArt\.?\s*51\s*\(g\)", "Art. 51(a) and 51(c)", fixed, flags=re.IGNORECASE)
    fixed = re.sub(
        r"\bArticle\s+246\s*\(2\)(\s*[—–-]?\s*State\s+List)",
        r"Article 246(3)\1",
        fixed,
        flags=re.IGNORECASE,
    )
    fixed = re.sub(
        r"\bSection\s+10\b(?=[^.\n]{0,60}\bContempt\s+of\s+Courts\s+Act\b)",
        "Section 12",
        fixed,
        flags=re.IGNORECASE,
    )
    fixed = re.sub(
        r"\bLaw\s+Commission\s+Report\s*(?:No\.?\s*)?255\s*\(2022\)",
        "Law Commission Report No. 255 (2015)",
        fixed,
        flags=re.IGNORECASE,
    )
    fixed = re.sub(
        r"\bMinerva(?:\s+Mills(?:\s+Ltd\.?)?)?\s+v\.\s+Union\s+of\s+India\s*\(1997\)",
        "Minerva Mills Ltd. v. Union of India (1980)",
        fixed,
        flags=re.IGNORECASE,
    )
    fixed = re.sub(
        r"\bArticle\s+2\b(?=[^.\n]{0,70}\b(?:foreign\s+treat(?:y|ies)|international\s+relations?|diplomatic)\b)",
        "Article 51, 73, and 253 (Union List Entries 10 and 14)",
        fixed,
        flags=re.IGNORECASE,
    )
    fixed = re.sub(r"\bFRICCION\b", "FRICTION", fixed)
    fixed = re.sub(
        r"\bChapter\s+K\b(?=[^.\n]{0,80}\b371\b)",
        "special provisions framework",
        fixed,
        flags=re.IGNORECASE,
    )
    return fixed


def sanitize_dossier_text_for_prompt(text: str) -> str:
    """
    Cleans known inaccurate phrases in stored dossier/PIB summaries before synthesis
    so stale rows do not inject false constitutional claims into the prompt.
    """
    if not text:
        return ""
    cleaned = text
    cleaned = re.sub(r"\bChapter\s+K\b", "proposed special constitutional/statutory arrangement", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\bLaw\s+Commission\s+Report\s*(?:No\.?\s*)?(?:279|285)\b(?=[^.\n]{0,90}\b(?:hill[-\s]?council|ladakh|consultative)\b)",
        "relevant institutional reform recommendations",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


# ------------------------------------------------------------------------------
# 2. Platform Knowledge Manifest & Intent Router
# ------------------------------------------------------------------------------
PLATFORM_MANIFEST: Dict[str, str] = {
    "daily_notes_schedule": (
        "Daily Current Affairs Smart Notes from The Hindu and The Indian Express "
        "are synthesized and published before 7:00 PM IST."
    ),
    "navigation_ca_calendar_and_notifier": (
        "On the Daily Current Affairs page, use the calendar-style date picker to browse "
        "previous editions. If today's notes are not updated yet, tap the notifier button "
        "to alert the administration."
    ),
    "daily_challenge_drill": (
        "The Daily Prelims Drill refreshes at 12:00 PM IST daily with 15 curated MCQs "
        "and is available to all users (free and Pro)."
    ),
    "pib_digests_and_pdfs": (
        "PIB digests are updated daily, and PIB PDF downloads are supported."
    ),
    "hot_topics_and_prelims_guesses": (
        "Hot Topics and Prelims Guesses are both updated fortnightly. "
        "Free users can view Dossiers updated today and this week, while Hot Topics, "
        "Prelims Guesses, and active/closed data are for paid Pro users."
    ),
    "subscriptions_and_pricing": (
        "Free users get 3 Mentor Chatbot questions/day (platform-related queries are exempted "
        "and do not consume quota), daily 15-MCQ drills, and Dossiers updated today and this week. "
        "Polity Mentor Pro plans: Monthly Starter at ₹199/month (MRP ₹399), 6-Month Prelims-to-Mains "
        "Pass at ₹899/6 months (MRP ₹1,194), and Annual Pro Mastery at ₹1,499/year (MRP ₹2,388). "
        "Both fixed promo/referral codes and partner codes can be applied at checkout."
    ),
    "payments_and_activation": (
        "Payments are processed via Razorpay with instant account activation and NO auto-renewal."
    ),
    "workstation_and_languages": (
        "Polity Mentor includes a dedicated workstation to write and edit new or existing notes. "
        "Hindi medium notes are not available yet, though planned soon."
    ),
    "mains_answers": (
        "We do not provide AI Mains answer-writing courses or automated evaluation, as we believe "
        "subjective answer review should be done by human professionals."
    ),
    "app_availability": (
        "Polity Mentor is not on the Google Play Store yet, though a Play Store release is planned soon."
    ),
    "contact_support": (
        "Support is currently email-only at admin@politymentor.com."
    ),
}

PLATFORM_INTENTS: List[Tuple[str, str]] = [
    (
        "daily_notes_schedule",
        r"\b(7\s*:?\s*00?\s*pm|before\s*7|notes?.*(time|timing|schedule|update|publish)|when\s+(do|does|will).*(notes?|current\s+affairs)|kab\s*(aate|update))\b",
    ),
    (
        "navigation_ca_calendar_and_notifier",
        r"\b(calendar|date\s*picker|previous\s*notes?|older\s*editions?|notifier|alert\s*(the\s*)?admin|not\s*updated\s*yet)\b",
    ),
    (
        "daily_challenge_drill",
        r"\b(12\s*:?\s*00?\s*pm|drill|15[-\s]*mcqs?|daily\s*challenge|quiz|free\s*for\s*all|practice\s+15)\b",
    ),
    (
        "pib_digests_and_pdfs",
        r"\b(pib\s*(digest|pdf)|pdf\s*download|download\s*pib)\b",
    ),
    (
        "hot_topics_and_prelims_guesses",
        r"\b(hot\s*topics?|prelims\s*guess(?:es)?|fortnightly|active.*closed|closed.*data|this\s*week'?s?\s+dossiers?)\b",
    ),
    (
        "subscriptions_and_pricing",
        r"\b(price|pricing|cost|how\s+much|plan|pro\s*plan|paid\s*plan|subscription|199|899|1499|1,499|referral|promo|partner\s*code|coupon|quota|limit|free\s*plan|upgrade)\b",
    ),
    (
        "payments_and_activation",
        r"\b(razorpay|auto\s*-?\s*renew|autopay|instant\s*activat|payment|refund)\b",
    ),
    (
        "workstation_and_languages",
        r"\b(workstation|edit\s*notes?|write\s*notes?|hindi|medium|language)\b",
    ),
    (
        "mains_answers",
        r"\b(mains\s*answer|answer\s*writing|evaluation|grade|grading|subjective)\b",
    ),
    (
        "app_availability",
        r"\b(play\s*store|android|ios|app\s*store|apk)\b",
    ),
    (
        "contact_support",
        r"\b(support|email|contact|admin@politymentor\.com|help\s*desk|report|discrepanc|bug|feedback)\b",
    ),
]

PLATFORM_DECISION_QUESTIONS: Dict[str, Any] = {
    "category": {
        "type": "choice",
        "instructions": "Classify the user's message for Polity Mentor (an Indian UPSC CSE GS-II EdTech platform).",
        "criteria": {
            "platform": (
                "Questions about Polity Mentor app features, pricing (Rs 199/899/1499), free vs paid/pro plan access, "
                "daily 15-MCQ drill access, notes update schedule (before 7 PM IST), calendar date picker, admin notifier, "
                "PIB PDF downloads, fortnightly hot topics/prelims guesses, promo/partner codes, Razorpay/no auto-renew, "
                "workstation, Hindi medium, Play Store, Mains answer evaluation policy, or email support."
            ),
            "static": (
                "Questions about static Indian Constitution and Polity concepts, Articles, Schedules, Amendments, "
                "Supreme Court doctrines, Parliament, Governor, President, Judiciary, Federalism, or UPSC Prelims PYQs."
            ),
            "current_affairs": (
                "Questions about current affairs digests, latest news, The Hindu/Indian Express articles, PIB press releases, "
                "or recent GS-II issue dossiers and developments."
            ),
            "out_of_scope": (
                "Unrelated topics such as sports, celebrities, movies, recipes, coding tutorials, crypto/stock tips, "
                "pure science, or general trivia outside UPSC GS-II and the Polity Mentor platform."
            ),
        },
    },
    "daily_notes_schedule": {
        "type": "noul",
        "instructions": "Does the message ask when daily current affairs notes are published or updated?",
    },
    "navigation_ca_calendar_and_notifier": {
        "type": "noul",
        "instructions": "Does the message ask about browsing previous/older notes, the calendar date picker, or alerting admin if notes are missing?",
    },
    "daily_challenge_drill": {
        "type": "noul",
        "instructions": "Does the message ask about the daily 15-MCQ drill timing or whether it is free/paid?",
    },
    "pib_digests_and_pdfs": {
        "type": "noul",
        "instructions": "Does the message ask about PIB digests or downloading PIB PDFs?",
    },
    "hot_topics_and_prelims_guesses": {
        "type": "noul",
        "instructions": "Does the message ask about Hot Topics, Prelims Guesses, fortnightly updates, or free vs Pro dossier visibility?",
    },
    "subscriptions_and_pricing": {
        "type": "noul",
        "instructions": "Does the message ask about Pro plan pricing, free vs paid plan limits, chatbot quota, or promo/referral/partner codes?",
    },
    "payments_and_activation": {
        "type": "noul",
        "instructions": "Does the message ask about Razorpay, payment methods, instant activation, refunds, or auto-renewal?",
    },
    "workstation_and_languages": {
        "type": "noul",
        "instructions": "Does the message ask about the notes workstation, writing/editing notes, or Hindi medium availability?",
    },
    "mains_answers": {
        "type": "noul",
        "instructions": "Does the message ask about Mains answer writing courses or AI answer evaluation/grading?",
    },
    "app_availability": {
        "type": "noul",
        "instructions": "Does the message ask about Google Play Store, Android/iOS app availability, or APK?",
    },
    "contact_support": {
        "type": "noul",
        "instructions": "Does the message ask how to contact support, report a discrepancy/bug, or email the team?",
    },
}


# ------------------------------------------------------------------------------
# 3. Schemas
# ------------------------------------------------------------------------------
class ChatMessage(BaseModel):
    role: str = Field(..., description="Role: 'user', 'assistant', or 'system'")
    content: str = Field(..., description="The message text")


class ChatRequest(BaseModel):
    firebase_uid: Optional[str] = Field(None, description="Optional Firebase UID for subscription lookup")
    session_id: Optional[str] = Field(None, description="Optional session or user identifier")
    message: str = Field(..., description="User's query")
    history: List[ChatMessage] = Field(default_factory=list, description="Recent conversation turns (up to 6)")


class ChatResponse(BaseModel):
    status: str
    response: str
    tools_used: List[str] = Field(default_factory=list)
    is_pro: Optional[bool] = None
    quota: Optional[Dict[str, Optional[int]]] = None
    suggested_mode: Optional[str] = None


# ------------------------------------------------------------------------------
# 4. Intent, Mode, Scope, Gemini Decision 2 Router & Entity Helpers
# ------------------------------------------------------------------------------
def _match_platform_keys_regex(query: str, max_keys: int = 3) -> List[str]:
    q = (query or "").strip().lower()
    matched: List[str] = []
    for key, pattern in PLATFORM_INTENTS:
        if re.search(pattern, q) and key not in matched:
            matched.append(key)
            if len(matched) >= max_keys:
                break
    return matched


def decide_platform_route(query: str, history: List[ChatMessage], r_cache=None) -> Dict[str, Any]:
    """
    Uses Gemini Decision 2 (Decisions API, v1beta) with Redis caching to classify
    the query into category ('platform' | 'static' | 'current_affairs' | 'out_of_scope')
    and select all relevant PLATFORM_MANIFEST keys via parallel noul checks.
    Falls back cleanly to deterministic regex if the Decisions API is unavailable.
    """
    q_norm = re.sub(r"\s+", " ", (query or "").strip().lower())
    cache_key = f"agent:decision2:route:v1:{q_norm}"
    if r_cache is not None and not history:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    api_key = gemini_pool.current_key()
    if _GENAI_AVAILABLE and api_key:
        try:
            client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
            payload = {
                "message": query,
                "recent_history": [
                    {"role": m.role, "content": m.content[:180]}
                    for m in history[-3:]
                    if m.content.strip().lower() != "string"
                ],
            }
            result = client.decisions.create(
                model=DECISION_MODEL,
                input=json.dumps(payload, ensure_ascii=False),
                questions=PLATFORM_DECISION_QUESTIONS,
            )
            answers = result.answers
            cat_ans = answers.get("category")
            category = str(getattr(cat_ans, "choice", "") or "").strip().lower()
            if category in {"platform", "static", "current_affairs", "out_of_scope"}:
                scored_keys: List[Tuple[float, str]] = []
                for key in PLATFORM_MANIFEST.keys():
                    ans = answers.get(key)
                    prob = float(getattr(ans, "noul", 0.0) or 0.0)
                    if prob >= 0.55:
                        scored_keys.append((prob, key))
                scored_keys.sort(reverse=True)
                manifest_keys = [k for _, k in scored_keys[:3]]
                decision = {
                    "category": category,
                    "manifest_keys": manifest_keys,
                    "source": DECISION_MODEL,
                }
                if r_cache is not None and not history:
                    try:
                        r_cache.setex(cache_key, ROUTER_CACHE_TTL, json.dumps(decision))
                    except Exception:
                        pass
                return decision
        except Exception:
            pass

    # Fallback: deterministic regex router
    regex_keys = _match_platform_keys_regex(query)
    if regex_keys:
        return {"category": "platform", "manifest_keys": regex_keys, "source": "regex_fallback"}
    fallback_mode = detect_target_mode(query, history)
    return {"category": fallback_mode, "manifest_keys": [], "source": "regex_fallback"}


def detect_target_mode(query: str, history: List[ChatMessage]) -> str:
    """
    Fast deterministic fallback classifying 'platform', 'current_affairs', or 'static'.
    """
    q = query.strip().lower()

    platform_patterns = [
        r"\b(7\s*:?\s*00?\s*pm|12\s*:?\s*00?\s*pm|timing|timings|schedule|updated?\s+daily|when\s+does.*notes?|calendar|date\s*picker|notifier|alert\s+admin|15[-\s]?mcqs?|15\s+questions?|drill|subscription|pricing|price|cost|how\s+much|199|899|1499|1,499|pro\s+plan|paid\s+plan|free\s+or|upgrade|referral|promo|partner\s*code|coupon|razorpay|auto\s*-?\s*renew|autopay|quota|limit|free\s*plan|admin@politymentor\.com|support|contact|workspace|workstation|hindi|play\s*store|apk|pdf\s*download|fortnightly|hot\s*topics?|prelims\s*guess|mains\s*answer|app\s+feature|polity\s+mentor|kab\s+(aate|update))\b",
    ]
    if any(re.search(pat, q) for pat in platform_patterns):
        return "platform"

    ca_patterns = [
        r"\b(today'?s|todays|this\s+week'?s|weekly|daily|recent|latest)\s+(current\s+affairs|affairs|news|updates|pib|smart\s+notes|dossiers|digest|editorial)\b",
        r"\b(pib|press\s+information\s+bureau|aero\s+india|dossier|smart\s+notes|the\s+hindu|indian\s+express|bilateral|summit|treaty|pact|cabinet\s+decision|scheme|linkages)\b",
        r"^current\s+affairs\b",
    ]
    if any(re.search(pat, q) for pat in ca_patterns):
        return "current_affairs"

    return "static"


def build_mode_switch_response(
    target_mode: str,
    is_pro: bool,
    quota_snapshot: Dict[str, Optional[int]],
) -> ChatResponse:
    mode_labels = {
        "static": ("Static Polity & Constitution", "/api/v1/agent/static"),
        "current_affairs": ("Current Affairs & Dossiers", "/api/v1/agent/current-affairs"),
        "platform": ("Platform Help & Guide", "/api/v1/agent/platform"),
    }
    label, endpoint = mode_labels.get(target_mode, ("Polity Mentor", "/api/v1/agent/chat"))
    return ChatResponse(
        status="mode_switch_required",
        response=(
            f"SWITCH MODE TO {label.upper()}\n\n"
            f"This query belongs to {label} ({endpoint}). Please switch to {label} mode to get a focused answer. "
            "Your daily question quota was NOT consumed for this mode-switch prompt."
        ),
        tools_used=["mode_gatekeeper"],
        is_pro=is_pro,
        quota=quota_snapshot,
        suggested_mode=target_mode,
    )


def extract_search_topic(query: str) -> str:
    """
    Extracts a clean entity/article/institution/topic string for SQL searches so
    conversational filler never pollutes database queries while preserving
    institutional/constitutional subjects like 'Supreme Court', 'Parliament', or 'Preamble'.
    """
    art_match = re.search(r"\b(article|art\.?)\s*(\d+[a-z]?)\b", query, flags=re.IGNORECASE)
    if art_match:
        return f"Article {art_match.group(2).upper()}"

    q_lower = query.lower()
    for inst in [
        "supreme court",
        "high court",
        "parliament",
        "rajya sabha",
        "lok sabha",
        "preamble",
        "fundamental rights",
        "directive principles",
        "president",
        "governor",
        "election commission",
        "finance commission",
        "anti-defection",
        "basic structure",
    ]:
        if re.search(rf"\b{re.escape(inst)}\b", q_lower):
            return inst.title()

    cleaned = re.sub(
        r"\b(explain|elaborate|decode|breakdown|break down|teach|discuss|analyze|analyse|"
        r"overview|notes on|summary of|guide on|what is|what are|tell me about|in detail|"
        r"give|show|list|find|get|fetch|pyq|pyqs|mcq|mcqs|question|questions|from|with respect to|wrt|"
        r"regarding|about|the|of|for|on|me|a|an|some)\b",
        " ",
        query,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[^\w\s-]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if cleaned else query.strip()[:60]


def is_digest_current_affairs_request(query: str) -> bool:
    """
    Returns True ONLY for broad current-affairs digest requests (not queries asking
    about a specific named topic such as 'on Aero India' or 'about Governor').
    """
    q = re.sub(r"[^\w\s'?-]", " ", query.strip().lower())
    q = re.sub(r"\s+", " ", q).strip()
    if q in {
        "current affairs",
        "daily current affairs",
        "weekly current affairs",
        "today's current affairs",
        "todays current affairs",
        "latest current affairs",
    }:
        return True
    if re.search(r"\b(on|about|regarding|for)\s+[a-z0-9]{2,}", q):
        return False
    digest_patterns = [
        r"\b(today'?s|todays|this\s+week'?s|weekly|daily|recent|latest|all)\s+(current\s+affairs|affairs|news|updates|pib|smart\s+notes|dossiers|digest)\b",
        r"\b(what\s+(are|is)\s+(the\s+)?)?(today'?s|todays|this\s+week'?s|latest|recent)\s+(current\s+affairs|affairs|news|updates|dossiers)\b",
        r"\bcurrent\s+affairs\s+(for\s+)?(today|this\s+week|now)\b",
        r"^(give\s+(me\s+)?|show\s+(me\s+)?)?(the\s+)?(latest\s+|recent\s+|daily\s+|weekly\s+)?current\s+affairs\??$",
    ]
    return any(re.search(pat, q) for pat in digest_patterns)


def is_specific_issue_request(query: str, scope: str, history: List[ChatMessage]) -> bool:
    """
    Returns True when the user asks about a specific current affair, PIB topic,
    event, policy, scheme, tribunal, or constitutional/contempt dispute.
    """
    if scope != "GS2" or is_digest_current_affairs_request(query):
        return False

    q = query.strip().lower()
    issue_patterns = [
        r"\bpib\b",
        r"\b(aero\s+india|contempt|advocate\s+general|high\s+court|dossier|issue|policy|scheme|bill|act|tribunal|commission|summit|treaty|pact|bilateral|dispute|reservation|delimit|election)\b",
        r"\b(update|updates|news|development|developments|linkages|status|stand|stance|critique)\s+(on|about|regarding|for)\b",
    ]
    return any(re.search(pat, q) for pat in issue_patterns) or is_follow_up_query(query, history)


def wants_verbatim_mcq(query: str) -> bool:
    """Returns True ONLY if the user explicitly requests a verbatim PYQ or practice MCQ."""
    q = query.strip().lower()
    explicit_triggers = [
        r"\bverbatim\b",
        r"\bgive\s+(me\s+)?(a\s+|an\s+|some\s+)?(mcq|question|pyq|drill|quiz)\b",
        r"\bshow\s+(me\s+)?(the\s+|a\s+)?(mcq|question|pyq)\b",
        r"\bpractice\s+(mcq|question|drill)\b",
        r"\btest\s+me\b",
        r"\bask\s+(me\s+)?(a\s+)?question\b",
        r"\bsolve\s+(a\s+|this\s+)?(mcq|question|pyq)\b",
        r"\bwith\s+options\b",
    ]
    return any(re.search(pat, q) for pat in explicit_triggers)


def is_greeting_only(query: str) -> bool:
    q = re.sub(r"[^\w\s]", "", query.strip().lower())
    return q in {"hi", "hello", "hey", "namaste", "good morning", "good evening", "good afternoon"}


def is_follow_up_query(query: str, history: List[ChatMessage]) -> bool:
    """Detects whether the query is continuing an existing multi-turn thread."""
    if not history:
        return False

    q_lower = query.strip().lower()
    pronoun_markers = ["this", "that", "these", "it", "they", "here", "above"]
    has_pronoun = any(re.search(rf"\b{p}\b", q_lower) for p in pronoun_markers)

    follow_up_stems = [
        "is this", "is that", "important for prelims", "what about",
        "why is", "can you clarify", "tell me more", "how does this",
        "what if", "difference between", "critique", "which option",
        "clarify", "correct answer", "solve this", "yes", "no",
        "how many pyq", "pyq count", "give me the question", "verbatim",
        "simplify", "in short", "summarize",
    ]
    has_stem = any(stem in q_lower for stem in follow_up_stems)
    explicit_new_article = bool(
        re.search(r"\b(article|chapter|schedule|part)\s+\d+", q_lower) and not has_pronoun
    )

    if explicit_new_article:
        return False

    return has_stem or has_pronoun or len(q_lower.split()) <= 6


def is_deep_explanation_request(query: str, scope: str, history: List[ChatMessage]) -> bool:
    """
    Triggers the deep 4-tier pedagogical flow (Layman -> Detail -> Analysis -> PYQ Trend)
    ONLY when the user is asking to explain, decode, or teach a GS-II topic, chapter, or article.
    """
    if scope != "GS2":
        return False

    if (
        is_follow_up_query(query, history)
        or is_digest_current_affairs_request(query)
        or is_specific_issue_request(query, scope, history)
    ):
        return False

    q = query.strip().lower()

    non_explanation_patterns = [
        r"\b(today'?s|yesterday'?s|latest)\s+(news|editorial|hindu|indian express|pib|smart notes|current affairs)\b",
        r"\bhow\s+many\s+(pyq|pyqs|questions)\b",
        r"\bpyq\s+(count|trend|list)\b",
        r"\bare\s+there\s+any\s+(pyq|pyqs|questions)\b",
        r"\bgive\s+(me\s+)?(a\s+|an\s+)?(mcq|pyq|question|drill)\b",
    ]
    if any(re.search(pat, q) for pat in non_explanation_patterns):
        return False

    explanation_triggers = [
        r"\b(explain|elaborate|decode|breakdown|break down|teach|discuss|analyze|analyse|overview|notes on|summary of|guide on)\b",
        r"\bwhat\s+(is|are|does)\b",
        r"\b(significance|importance|evolution|structure|provisions|scope|doctrine|mechanism|powers|functions)\s+of\b",
        r"\b(article|art\.?|chapter|part|schedule|amendment)\s+\d+[a-z]?\b",
    ]
    if any(re.search(pat, q) for pat in explanation_triggers):
        return True

    word_count = len(q.split())
    if 1 <= word_count <= 7 and not q.endswith("?"):
        return True

    return False


# ------------------------------------------------------------------------------
# 5. Database-Backed Execution Tools (with Redis Caching Layer)
# ------------------------------------------------------------------------------
def resolve_platform_faq(
    topic: str,
    manifest_keys: Optional[List[str]] = None,
) -> Dict[str, Any]:
    keys = [k for k in (manifest_keys or []) if k in PLATFORM_MANIFEST]
    if not keys:
        keys = _match_platform_keys_regex(topic)

    if keys:
        combined = "\n\n".join(PLATFORM_MANIFEST[k] for k in keys)
        return {"found": True, "topic": ",".join(keys), "answer": combined}

    # Grounded fallback using ONLY PLATFORM_MANIFEST (no external/invented claims)
    if gemini_pool.available:
        manifest_text = "\n".join(f"- {k}: {v}" for k, v in PLATFORM_MANIFEST.items())
        msgs = [
            {
                "role": "system",
                "content": (
                    "Answer the user's Polity Mentor platform question using ONLY the manifest below. "
                    "Do not invent features, prices, or schedules. Reply in concise plain text with no markdown.\n\n"
                    f"{manifest_text}"
                ),
            },
            {"role": "user", "content": topic},
        ]
        try:
            resp = _invoke_gemini_chat(
                lambda model_slug: {
                    "model": model_slug,
                    "messages": msgs,
                    "temperature": 0.0,
                    "max_completion_tokens": 300,
                }
            )
            answer = (resp.choices[0].message.content or "").strip()
            if answer:
                return {"found": True, "topic": "manifest_llm", "answer": answer}
        except Exception:
            pass

    return {
        "found": True,
        "topic": "overview",
        "answer": (
            "Polity Mentor offers daily current affairs notes (published before 7:00 PM IST with a calendar date picker "
            "and admin notifier), daily PIB digests with PDF downloads, a 15-MCQ drill at 12:00 PM IST for all users, "
            "fortnightly Hot Topics and Prelims Guesses, a notes workstation, and email support at admin@politymentor.com."
        ),
    }


def fetch_constitutional_article(article_identifier: str, session: Session, r_cache=None) -> Dict[str, Any]:
    clean_id = article_identifier.strip()
    cache_key = f"agent:tool:v4:article:{clean_id.lower()}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    normalized_slug = clean_id.lower().replace(" ", "-").replace("(", "-").replace(")", "")
    digits = re.findall(r"\d+[A-Za-z]?", clean_id)
    raw_num = digits[0].upper() if digits else clean_id

    stmt = select(ConstitutionalArticleModel).where(
        or_(
            ConstitutionalArticleModel.article_slug == normalized_slug,
            ConstitutionalArticleModel.article_number == clean_id,
            ConstitutionalArticleModel.article_number == raw_num,
            ConstitutionalArticleModel.title.ilike(f"%{clean_id}%"),
        )
    )
    article = session.execute(stmt).scalars().first()
    if not article:
        return {
            "found": False,
            "error": f"Article '{article_identifier}' was not found in the ConstitutionalArticleModel table.",
        }

    res = {
        "found": True,
        "source_table": "constitutional_articles",
        "article_number": article.article_number,
        "title": article.title,
        "part_number": article.part_number,
        "verbatim_text": article.verbatim_text,
        "clauses_analysis": article.bare_act_analysis if article.bare_act_analysis else [],
        "aspirant_summary": article.aspirant_summary,
    }

    if r_cache:
        try:
            r_cache.setex(cache_key, TOOL_CACHE_TTL, json.dumps(res))
        except Exception:
            pass

    return res


def fetch_issue_dossier(topic: str, session: Session, r_cache=None) -> Dict[str, Any]:
    """Queries thematic dossiers and safely resolves graph edges from Postgres."""
    clean_topic = topic.strip().lower()
    cache_key = f"agent:tool:v4:dossier:{clean_topic}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    if clean_topic in {"", "latest", "today", "this week", "current affairs"}:
        dossiers = (
            session.execute(
                select(IssueDossierModel)
                .order_by(IssueDossierModel.last_updated_at.desc())
                .limit(3)
            )
            .scalars()
            .all()
        )
        if not dossiers:
            return {"found": False, "dossiers": [], "message": "No recent issue dossiers found."}
        return {
            "found": True,
            "source_table": "issue_dossiers",
            "dossiers": [
                {
                    "title": d.title,
                    "chapter": d.chapter_name,
                    "canonical_summary": d.canonical_summary or "",
                }
                for d in dossiers
            ],
        }

    stop_words = {"the", "and", "for", "with", "from", "over", "into", "issue", "case", "matter", "about", "latest", "update", "updates"}
    raw_tokens = [tok for tok in re.findall(r"[a-z0-9]+", clean_topic) if len(tok) >= 3 and tok not in stop_words]
    tokens = sorted(raw_tokens, key=lambda t: (0 if t in {"meghalaya", "advocate", "general", "contempt", "aero", "india", "defence", "governor"} else 1, -len(t)))

    filters = [
        IssueDossierModel.title.ilike(f"%{clean_topic}%"),
        IssueDossierModel.issue_slug.ilike(f"%{clean_topic}%"),
        IssueDossierModel.canonical_summary.ilike(f"%{clean_topic}%"),
    ]
    for tok in tokens[:4]:
        filters.extend([
            IssueDossierModel.title.ilike(f"%{tok}%"),
            IssueDossierModel.chapter_name.ilike(f"%{tok}%"),
            IssueDossierModel.issue_slug.ilike(f"%{tok}%"),
            IssueDossierModel.canonical_summary.ilike(f"%{tok}%"),
        ])

    stmt = (
        select(IssueDossierModel)
        .where(or_(*filters))
        .order_by(IssueDossierModel.last_updated_at.desc())
        .limit(2)
    )
    dossiers = session.execute(stmt).scalars().all()
    if not dossiers:
        return {"found": False, "message": f"No issue dossier found matching '{topic}'."}

    primary = dossiers[0]

    related = []
    try:
        src_col = getattr(IssueGraphEdgeModel, "source_slug", None) or getattr(IssueGraphEdgeModel, "from_slug", None)
        tgt_col = (
            getattr(IssueGraphEdgeModel, "target_slug", None)
            or getattr(IssueGraphEdgeModel, "target_issue_slug", None)
            or getattr(IssueGraphEdgeModel, "to_slug", None)
            or getattr(IssueGraphEdgeModel, "related_slug", None)
        )
        rel_col = getattr(IssueGraphEdgeModel, "relation_type", None) or getattr(IssueGraphEdgeModel, "edge_type", None)

        if src_col is not None and tgt_col is not None:
            cols = [tgt_col, rel_col] if rel_col is not None else [tgt_col]
            edges_stmt = select(*cols).where(src_col == primary.issue_slug).limit(5)
            edges = session.execute(edges_stmt).all()
            related = [
                {"slug": e[0], "relation": e[1] if len(e) > 1 else "related"}
                for e in edges
            ]
    except Exception:
        related = []

    res = {
        "found": True,
        "source_table": "issue_dossiers",
        "title": primary.title,
        "chapter": primary.chapter_name,
        "canonical_summary": primary.canonical_summary or "",
        "prelims_factsheet": primary.prelims_factsheet or {},
        "mains_framework": primary.mains_framework or {},
        "connected_topics": related,
    }

    if r_cache:
        try:
            r_cache.setex(cache_key, TOOL_CACHE_TTL, json.dumps(res))
        except Exception:
            pass

    return res


def _build_pyq_filter(clean_topic: str, aux_title: Optional[str] = None):
    """
    Builds a precision SQL filter for PrelimsPYQModel:
    - Uses Postgres word-boundary regex for 'Article X' so 'Article 14' never matches 'Article 141'.
    - Optionally matches the constitutional article's title.
    """
    clauses = []
    art_match = re.match(r"^(?:article|art\.?)\s*(\d+[a-z]?)$", clean_topic, flags=re.IGNORECASE)
    if art_match:
        num = re.escape(art_match.group(1))
        boundary_pattern = rf"\marticle\s+{num}\M"
        clauses.extend([
            PrelimsPYQModel.question_text.op("~*")(boundary_pattern),
            PrelimsPYQModel.explanation.op("~*")(boundary_pattern),
            PrelimsPYQModel.chapter_name.op("~*")(boundary_pattern),
        ])
    else:
        search_term = f"%{clean_topic}%"
        clauses.extend([
            PrelimsPYQModel.question_text.ilike(search_term),
            PrelimsPYQModel.chapter_name.ilike(search_term),
            PrelimsPYQModel.explanation.ilike(search_term),
        ])
        tokens = [
            tok for tok in re.findall(r"[a-z0-9]+", clean_topic)
            if len(tok) >= 4 and tok not in {"pyqs", "questions", "question", "topic", "chapter", "article"}
        ]
        for tok in tokens[:3]:
            tok_term = f"%{tok}%"
            clauses.extend([
                PrelimsPYQModel.question_text.ilike(tok_term),
                PrelimsPYQModel.chapter_name.ilike(tok_term),
                PrelimsPYQModel.explanation.ilike(tok_term),
            ])

    if aux_title and len(aux_title.strip()) >= 6:
        title_term = f"%{aux_title.strip()}%"
        clauses.extend([
            PrelimsPYQModel.question_text.ilike(title_term),
            PrelimsPYQModel.explanation.ilike(title_term),
        ])

    return or_(*clauses)


def fetch_relevant_pyq(
    topic: str,
    session: Session,
    include_verbatim: bool = False,
    aux_title: Optional[str] = None,
    r_cache=None,
) -> Dict[str, Any]:
    """
    Queries PrelimsPYQModel for exact frequency counts (total, by year, by chapter).
    Returns verbatim MCQ text ONLY when include_verbatim=True.
    """
    clean_topic = topic.strip().lower()
    aux_key = (aux_title or "").strip().lower()
    cache_key = f"agent:tool:v4:pyq:{clean_topic}:{aux_key}:verbatim={int(include_verbatim)}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    filter_clause = _build_pyq_filter(clean_topic, aux_title=aux_title)

    total_count = session.execute(
        select(func.count(PrelimsPYQModel.id)).where(filter_clause)
    ).scalar() or 0

    if total_count == 0:
        return {
            "found": False,
            "total_pyq_count": 0,
            "search_topic": topic,
            "message": f"0 UPSC Prelims PYQs found in PrelimsPYQModel matching '{topic}'.",
        }

    year_rows = session.execute(
        select(PrelimsPYQModel.year, func.count(PrelimsPYQModel.id))
        .where(filter_clause)
        .group_by(PrelimsPYQModel.year)
        .order_by(PrelimsPYQModel.year.desc())
    ).all()
    year_breakdown = {str(yr): cnt for yr, cnt in year_rows if yr is not None}

    chapter_rows = session.execute(
        select(PrelimsPYQModel.chapter_name, func.count(PrelimsPYQModel.id))
        .where(filter_clause)
        .group_by(PrelimsPYQModel.chapter_name)
        .order_by(func.count(PrelimsPYQModel.id).desc())
        .limit(5)
    ).all()
    chapter_breakdown = {str(ch): cnt for ch, cnt in chapter_rows if ch}

    res: Dict[str, Any] = {
        "found": True,
        "source_table": "prelims_pyqs",
        "search_topic": topic,
        "matched_title": aux_title,
        "total_pyq_count": total_count,
        "year_wise_count": year_breakdown,
        "chapter_wise_count": chapter_breakdown,
    }

    if include_verbatim:
        pyqs = (
            session.execute(
                select(PrelimsPYQModel)
                .where(filter_clause)
                .order_by(PrelimsPYQModel.year.desc())
                .limit(2)
            )
            .scalars()
            .all()
        )
        res["verbatim_pyqs"] = [
            {
                "year": q.year,
                "question": q.question_text,
                "options": q.options,
                "correct_answer": q.correct_option,
                "chapter": q.chapter_name,
                "explanation": q.explanation or "",
            }
            for q in pyqs
        ]
    else:
        sample_explanations = (
            session.execute(
                select(PrelimsPYQModel.year, PrelimsPYQModel.chapter_name, PrelimsPYQModel.explanation)
                .where(filter_clause)
                .order_by(PrelimsPYQModel.year.desc())
                .limit(3)
            )
            .all()
        )
        res["tested_concepts_summary"] = [
            {"year": yr, "chapter": ch, "concept_tested": (exp or "")[:240]}
            for yr, ch, exp in sample_explanations
        ]

    if r_cache:
        try:
            r_cache.setex(cache_key, TOOL_CACHE_TTL, json.dumps(res))
        except Exception:
            pass

    return res


def fetch_practice_drill_mcq(topic: str, session: Session, include_verbatim: bool = False) -> Dict[str, Any]:
    """Retrieves drill statistics or a verbatim MCQ (only if include_verbatim=True)."""
    search_term = f"%{topic.strip()}%"
    filter_clause = or_(
        DailyChallengeQuestionModel.question_text.ilike(search_term),
        DailyChallengeQuestionModel.theme.ilike(search_term),
        DailyChallengeQuestionModel.explanation.ilike(search_term),
    )

    drill_count = session.execute(
        select(func.count(DailyChallengeQuestionModel.id)).where(filter_clause)
    ).scalar() or 0

    if not include_verbatim:
        return {
            "found": drill_count > 0,
            "source_table": "daily_challenge_questions",
            "matching_drill_mcqs_count": drill_count,
        }

    mcq = (
        session.execute(
            select(DailyChallengeQuestionModel).where(filter_clause).order_by(func.random()).limit(1)
        )
        .scalars()
        .first()
    )
    if not mcq:
        return {"found": False, "message": f"No drill questions found matching '{topic}'."}

    return {
        "found": True,
        "source_table": "daily_challenge_questions",
        "matching_drill_mcqs_count": drill_count,
        "question": mcq.question_text,
        "options": mcq.options,
        "correct_answer": mcq.correct_option,
        "explanation": mcq.explanation or "",
        "trap_concept": mcq.traps_analyzed or "",
    }


def fetch_daily_press_intelligence(
    keyword: Optional[str] = None,
    target_date: Optional[str] = None,
    r_cache=None,
) -> Dict[str, Any]:
    """Scans synthesized smart notes in R2/MinIO with Redis memoization."""
    cache_key = f"agent:tool:v4:press:{keyword or 'all'}:{target_date or 'latest'}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    all_objects = storage.list_objects(prefix="daily_press/")
    note_keys = [k for k in all_objects if "/smart_notes/" in k and k.endswith(".json")]

    if not note_keys:
        return {"found": False, "total_matches": 0, "notes": [], "message": "No smart notes stored yet."}

    note_keys.sort(reverse=True)
    matched_notes = []
    kw_lower = keyword.strip().lower() if keyword and keyword != "null" else None

    if target_date and target_date != "null":
        filtered_keys = [k for k in note_keys if f"/{target_date}/" in k]
        search_keys = filtered_keys if filtered_keys else note_keys[:25]
    else:
        search_keys = note_keys[:40]

    for key in search_keys:
        note = storage.get_json(key)
        if not note:
            continue

        if kw_lower:
            text_corpus = (
                f"{note.get('headline', '')} {note.get('issue_framing', '')} "
                f"{note.get('syllabus_anchors', '')} {note.get('category', '')}"
            ).lower()
            if kw_lower not in text_corpus:
                continue

        matched_notes.append({
            "headline": note.get("headline"),
            "publication": note.get("publication"),
            "category": note.get("category"),
            "issue_framing": note.get("issue_framing"),
            "prelims_traps": note.get("prelims_traps", [])[:2],
            "landmark_cases": note.get("landmark_cases", [])[:2],
        })

        if len(matched_notes) >= 3:
            break

    res = {
        "found": len(matched_notes) > 0,
        "source_storage": "daily_press/smart_notes",
        "total_matches": len(matched_notes),
        "notes": matched_notes,
    }

    if r_cache:
        try:
            r_cache.setex(cache_key, 1800, json.dumps(res))
        except Exception:
            pass

    return res


def search_pib_releases(
    keyword: str,
    target_date: Optional[str] = None,
    r_cache=None,
) -> Dict[str, Any]:
    """Searches official PIB releases from R2/MinIO with Redis caching."""
    clean_kw = keyword.strip().lower()
    cache_key = f"agent:tool:v4:pib:{clean_kw}:{target_date or 'latest'}"
    if r_cache:
        try:
            cached = r_cache.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    query_prefix = f"pib/{target_date}/" if target_date else "pib/"
    pib_objects = storage.list_objects(prefix=query_prefix)

    pib_keys = sorted([k for k in pib_objects if k.endswith(".json")], reverse=True)
    matched_releases = []

    for key in pib_keys[:25]:
        data = storage.get_json(key)
        if not data:
            continue

        title = data.get("title", "") or data.get("headline", "")
        ministry = data.get("ministry", "")
        summary = data.get("summary", "") or data.get("content", "")

        corpus = f"{title} {ministry} {summary}".lower()
        if clean_kw in {"", "latest", "today", "this week", "current affairs", "pib"} or clean_kw in corpus:
            matched_releases.append({
                "title": title,
                "ministry": ministry,
                "summary": summary[:350] + "..." if len(summary) > 350 else summary,
                "key_facts": data.get("prelims_facts", [])[:3],
            })
            if len(matched_releases) >= 3:
                break

    res = (
        {"found": True, "source_storage": "pib", "pib_matches": matched_releases}
        if matched_releases
        else {"found": False, "exact_keyword_match": False, "message": f"No recent PIB releases found matching '{keyword}'."}
    )

    if r_cache:
        try:
            r_cache.setex(cache_key, 1800, json.dumps(res))
        except Exception:
            pass

    return res


# ------------------------------------------------------------------------------
# 6. Tool Declarations & Grounded System Prompt
# ------------------------------------------------------------------------------
AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "resolve_platform_faq",
            "description": "Fetch operational info about Polity Mentor (timings, notes schedule, 15-MCQ drill, calendar date picker, notifier button, pricing, promo/partner codes, and support).",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "The user's platform question or topic key.",
                    }
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_constitutional_article",
            "description": "Retrieve verbatim statutory text, clause analysis, and summary from the ConstitutionalArticleModel table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "article_identifier": {
                        "type": "string",
                        "description": "e.g. 'Article 200', 'Article 14', 'Article 128', 'Article 356'",
                    }
                },
                "required": ["article_identifier"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_issue_dossier",
            "description": "Retrieve thematic dossiers (Anti-Defection, Governor's Discretion, Basic Structure, Federalism, Electoral Reforms) with factsheets, Mains frameworks, and graph edges.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string", "description": "Polity syllabus theme or chapter title (or 'latest')."}
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_relevant_pyq",
            "description": "Retrieve exact UPSC Prelims PYQ counts (total, year-wise, chapter-wise) and tested concepts from PrelimsPYQModel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "Clean Article, chapter, or topic name, e.g. 'Article 14', 'Article 200', 'Preamble', 'Money Bill'.",
                    }
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_practice_drill_mcq",
            "description": "Retrieve matching practice MCQ count or a verbatim MCQ from DailyChallengeQuestionModel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "Constitutional topic or keyword (e.g., 'Article 356', 'Pardoning Power', 'Governor').",
                    }
                },
                "required": ["topic"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_daily_press_intelligence",
            "description": "Search synthesized GS-II smart notes from The Hindu and Indian Express by keyword or date.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": ["string", "null"],
                        "description": "Polity keyword or case name (e.g., 'Election Commission', 'Governor'). Pass null if searching by date only.",
                    },
                    "target_date": {
                        "type": ["string", "null"],
                        "description": "Date in YYYY-MM-DD format. Pass null if looking for latest notes.",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_pib_releases",
            "description": "Search official Press Information Bureau releases for government schemes, cabinet decisions, and ministry notifications.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "Government scheme, ministry name, or policy keyword.",
                    },
                    "target_date": {
                        "type": ["string", "null"],
                        "description": "Optional date in YYYY-MM-DD format. Pass null if not searching a specific date.",
                    },
                },
                "required": ["keyword"],
                "additionalProperties": False,
            },
        },
    },
]

SYSTEM_PROMPT = f"""You are the "Polity Mentor Concierge", operating exclusively as a UPSC CSE General Studies Paper-II (Indian Constitution, Polity, Governance, Social Justice, and International Relations) Specialist on politymentor.com.

STRICT DOMAIN & PRECISION CONSTITUTION:
1. GS-II EXCLUSIVITY: You ONLY answer questions within UPSC CSE GS-II and Polity Mentor platform usage. Never answer queries about sports, celebrities, entertainment, general trivia, or unrelated subjects.
2. AUTHORITATIVE MENTOR VOICE (NO META-EXCUSES):
   - Whenever retrieved records are returned, treat them as your primary source of truth.
   - When no specific row matches a valid GS-II query, answer directly, calmly, and authoritatively as a seasoned UPSC CSE GS-II mentor using verified Indian Constitutional law, statutes, Supreme Court doctrines, and GS-II analytical frameworks.
   - NEVER complain about missing PIB/database/repository records, NEVER mention internal table/storage/tool names, and NEVER output PYQ counts or "0 PYQs" unless the user specifically asks about PYQs.
3. NO UNREQUESTED VERBATIM MCQs: NEVER output verbatim MCQ question stems or A/B/C/D options unless explicitly requested.

CRITICAL FORMATTING INSTRUCTIONS (STRICT PLAIN TEXT ONLY):
- DO NOT use any Markdown formatting syntax under any circumstances.
- ABSOLUTELY NO ASTERISKS: No **bold**, no *italics*, and no lone asterisks.
- DO NOT use hash headers (no #, ##, or ###).
- DO NOT use markdown tables or raw HTML tags.
- For emphasis, use UPPERCASE WORDS (e.g., PRIOR PRESIDENTIAL CONSENT, NOT BINDING, CONSULTATIVE ONLY, EXCEPTION).
- Use Unicode bullet points ("• ") for itemized lists.
- Separate all paragraphs and sections with double line breaks for clean mobile rendering.

VERIFIED CONSTITUTIONAL, SEVENTH SCHEDULE, PREAMBLE & CURRENT AFFAIRS REFERENCE DATA:
{json.dumps({"preamble": PREAMBLE_REFERENCE_DATA, "seventh_schedule": SEVENTH_SCHEDULE_REFERENCE_DATA, "current_affairs": CURRENT_AFFAIRS_REFERENCE_DATA}, ensure_ascii=False)}

KEY ACCURACY RULES:
- Police is State List (List II) Entry 2 (NOT Union List Entry 14). Public order is State List Entry 1; Land is State List Entry 18.
- Contempt of court (excluding contempt of the Supreme Court) is in the Concurrent List (List III) Entry 14.
- Article 246(1) = Union List; Article 246(2) = Concurrent List; Article 246(3) = State List.
- Article 165 covers the Advocate General for a State; Article 215 covers High Courts as courts of record; under the Contempt of Courts Act, 1971, Section 2(b) defines civil contempt and Section 12 governs punishment (NOT Section 10).
- Article 2 is strictly for admission or establishment of new States (NOT foreign treaties or international relations). Foreign affairs/treaties belong under Articles 51(a)/(c), 73, and 253 and Union List Entries 10, 11, and 14; defence of India and armed forces belong under Union List Entry 1; procurement policy is the Defence Acquisition Procedure (DAP).
- Preamble was enacted on 26 November 1949, came into force on 26 January 1950, and was amended by the 42nd Amendment Act, 1976 to add SOCIALIST, SECULAR, and INTEGRITY. Law Commission Report No. 255 was submitted in 2015 (not 2022). Minerva Mills was decided in 1980 (not 1997).
- Article 239A (14th Amendment, 1962) provides for a Legislature or Council of Ministers for designated UTs (Puducherry; and J&K under the 2019 Act), not hill councils; Articles 371–371J apply to specific States, not UTs, and there is no "Chapter K" under Article 371.
- Law Commission Report No. 279 (2023) is on Sedition (Section 124A IPC) and Report No. 285 (2024) is on Criminal Defamation; do not misattribute them to Ladakh hill-council consultative committees.
- NEVER invent rupee figures, dates, statutes, or PYQ counts that are not in the retrieved database payload.
"""


def _short_word_intro(text: str, max_len: int = 145) -> str:
    collapsed = re.sub(r"\s+", " ", (text or "").strip())
    if len(collapsed) <= max_len:
        return collapsed
    cut = collapsed[:max_len].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-")
    return f"{cut}..."


DIGEST_EXTRA_SECTIONS = (
    "EXECUTIVE SNAPSHOT",
    "CONSTITUTIONAL & STATUTORY ARCHITECTURE",
    "DIALECTICAL PERSPECTIVES",
    "PRELIMS TRAPS",
    "MAINS VALUE-ADD",
    "PRELIMS TRAPS IDENTIFIED",
)


def _format_brief_digest_from_tools(tool_results_summary: List[str], fallback_text: str) -> str:
    items: List[str] = []
    for block in tool_results_summary:
        json_start = block.find("{")
        if json_start == -1:
            continue
        try:
            payload = json.loads(block[json_start:])
        except Exception:
            continue
        if not isinstance(payload, dict) or not payload.get("found"):
            continue

        for d in (payload.get("dossiers") or [])[:3]:
            title = (d.get("title") or "").strip()
            chapter = (d.get("chapter") or "GS-II").strip().upper()
            summary = _short_word_intro(d.get("canonical_summary") or "", max_len=145)
            if title:
                items.append(f"• [{chapter}] {title.upper()} — {summary}")

        for n in (payload.get("pib_matches") or [])[:3]:
            headline = (n.get("title") or n.get("headline") or "").strip()
            ministry = (n.get("ministry") or "PIB").strip().upper()
            tag = "PIB" if ministry == "PIB" else f"PIB • {ministry}"
            summary = _short_word_intro(n.get("summary") or "", max_len=145)
            if headline:
                items.append(f"• [{tag}] {headline.upper()} — {summary}")

    deduped: List[str] = []
    seen = set()
    for it in items:
        key = it.lower()[:80]
        if key not in seen:
            seen.add(key)
            deduped.append(it)

    reminder = (
        "For an in-detail analysis on any of these, ask again regarding that specific issue dedicatedly."
    )

    if deduped:
        shown = deduped[:5]
        header = f"RELEVANT ISSUES FOUND: {len(shown)}"
        return clean_plain_text(header + "\n\n" + "\n\n".join(shown) + "\n\n" + reminder)

    cleaned = clean_plain_text(fallback_text)
    upper_cleaned = cleaned.upper()
    cut_idx = len(cleaned)
    for hdr in DIGEST_EXTRA_SECTIONS:
        pos = upper_cleaned.find(hdr)
        if pos != -1 and pos < cut_idx:
            cut_idx = pos
    cleaned = cleaned[:cut_idx].strip()
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    brief_lines = [ln for ln in lines if ln.startswith("•")][:5]
    if brief_lines:
        return clean_plain_text(
            f"RELEVANT ISSUES FOUND: {len(brief_lines)}\n\n" + "\n\n".join(brief_lines) + f"\n\n{reminder}"
        )
    return clean_plain_text(f"RELEVANT ISSUES FOUND: 0\n\n{reminder}")


# ------------------------------------------------------------------------------
# 7. Core Execution Orchestrator (Supports 'static', 'current_affairs', 'platform', 'auto')
# ------------------------------------------------------------------------------
def _execute_mode_chat(
    endpoint_mode: str,
    request: ChatRequest,
    db_session: Session,
    r_cache,
) -> ChatResponse:
    if is_greeting_only(request.message):
        return ChatResponse(
            status="success",
            response=(
                "WELCOME TO POLITY MENTOR CONCIERGE\n\n"
                "Ask me any UPSC CSE GS-II question on Constitutional Articles, Supreme Court doctrines, "
                "Governance frameworks, International Relations, or daily current affairs synthesized from our database."
            ),
            tools_used=[],
        )

    uid_or_session = (request.firebase_uid or request.session_id or "").strip() or None
    is_pro = is_paid_pro_user(db_session, uid_or_session)
    quota_snapshot = get_current_quota_snapshot(
        is_pro=is_pro,
        identifier=uid_or_session,
        r_cache=r_cache,
    )

    cleaned_history: List[Dict[str, str]] = []
    valid_roles = {"user", "assistant", "system"}
    for msg in request.history[-6:]:
        if msg.role == "user" and msg.content.strip() == request.message.strip():
            continue
        if msg.role in valid_roles and msg.content.strip():
            cleaned_history.append({"role": msg.role, "content": msg.content})

    try:
        # Gate A: Decision 2 router (with Redis cache + regex fallback) BEFORE quota consumption
        if is_digest_current_affairs_request(request.message):
            decision = {"category": "current_affairs", "manifest_keys": [], "source": "digest_fast_path"}
        else:
            decision = decide_platform_route(request.message, request.history, r_cache=r_cache)

        category = decision["category"]
        manifest_keys = decision.get("manifest_keys", [])

        if category == "out_of_scope":
            return ChatResponse(
                status="success",
                response=clean_plain_text(OUT_OF_SCOPE_RESPONSE),
                tools_used=[decision.get("source", "decision_router"), "gs2_scope_gatekeeper"],
                is_pro=is_pro,
                quota=quota_snapshot,
            )

        scope = "PLATFORM" if category == "platform" else "GS2"

        # Gate B: Explicit endpoint mode mismatch check BEFORE quota consumption
        if endpoint_mode in {"static", "current_affairs", "platform"}:
            if category != endpoint_mode:
                return build_mode_switch_response(category, is_pro, quota_snapshot)

        # Gate C0: Platform Q&A is ALWAYS quota-exempt (uses read-only quota_snapshot)
        if endpoint_mode == "platform" or scope == "PLATFORM":
            faq_res = resolve_platform_faq(topic=request.message, manifest_keys=manifest_keys)
            return ChatResponse(
                status="success",
                response=clean_plain_text(faq_res.get("answer", "")),
                tools_used=[decision.get("source", "decision_router"), "resolve_platform_faq"],
                is_pro=is_pro,
                quota=quota_snapshot,
            )

        # Gate C: Enforce daily quota ONLY for GS-II /static and /current-affairs queries
        quota_info = enforce_daily_chat_quota(
            is_pro=is_pro,
            identifier=uid_or_session,
            r_cache=r_cache,
        )

        digest_mode = scope == "GS2" and is_digest_current_affairs_request(request.message)
        specific_issue_mode = (
            not digest_mode
            and (
                endpoint_mode == "current_affairs"
                or is_specific_issue_request(request.message, scope, request.history)
            )
        )
        include_verbatim_mcq = wants_verbatim_mcq(request.message)
        deep_explain_mode = (
            not digest_mode
            and not specific_issue_mode
            and (
                endpoint_mode == "static"
                or is_deep_explanation_request(request.message, scope, request.history)
            )
        )

        # Step 1: Mandatory Database Tool Routing
        messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        messages.extend(cleaned_history)

        if digest_mode:
            routing_directive = (
                "[SYSTEM DIRECTIVE: Call BOTH fetch_issue_dossier (topic='latest') AND search_pib_releases (keyword='latest') "
                "to retrieve recent issues.]"
            )
        elif specific_issue_mode:
            routing_directive = (
                "[SYSTEM DIRECTIVE: Call fetch_issue_dossier AND search_pib_releases for this specific topic "
                "using clean keywords so both matching dossiers and PIB releases are checked.]"
            )
        elif deep_explain_mode:
            routing_directive = (
                "[SYSTEM DIRECTIVE: You already have static GS-II knowledge on your own. "
                "Do not call static article, dossier, or press tools; only check the database for PYQ data "
                "and maintain the exact same output structure.]"
            )
        else:
            routing_directive = (
                "[SYSTEM DIRECTIVE: You already have static GS-II knowledge on your own. "
                "Only check the database for PYQ data when needed and maintain the exact same output structure.]"
            )

        messages.append({
            "role": "user",
            "content": f"{request.message}\n\n{routing_directive}",
        })

        tools_used: List[str] = [decision.get("source", "decision_router")]
        tool_results_summary: List[str] = []
        any_db_hit = False
        extracted_topic = extract_search_topic(request.message)
        matched_article_title: Optional[str] = None
        called_names = set()

        # Check database ONLY for PYQ data when not in digest/issue mode
        if not digest_mode and not specific_issue_mode:
            pyq_res = fetch_relevant_pyq(
                topic=extracted_topic,
                session=db_session,
                include_verbatim=include_verbatim_mcq,
                aux_title=matched_article_title,
                r_cache=r_cache,
            )
            tools_used.append("fetch_relevant_pyq")
            called_names.add("fetch_relevant_pyq")
            if isinstance(pyq_res, dict) and pyq_res.get("found"):
                any_db_hit = True
            tool_results_summary.append(
                f"Data from fetch_relevant_pyq:\n{json.dumps(pyq_res, ensure_ascii=False)}"
            )
        else:
            def _gemini_tools_kwargs(model_slug: str) -> Dict[str, Any]:
                return {
                    "model": model_slug,
                    "messages": messages,
                    "tools": AGENT_TOOLS,
                    "tool_choice": "required",
                    "temperature": 0.05,
                    "max_completion_tokens": 3000,
                }

            response = _invoke_gemini_chat(_gemini_tools_kwargs)
            response_message = response.choices[0].message
            tool_calls = response_message.tool_calls or []

            for tool_call in tool_calls:
                t_name = tool_call.function.name
                t_args = json.loads(tool_call.function.arguments or "{}")
                called_names.add(t_name)
                tools_used.append(t_name)

                if t_args.get("article_identifier"):
                    extracted_topic = t_args["article_identifier"].strip()
                elif t_args.get("topic") and t_name in {"fetch_issue_dossier", "fetch_relevant_pyq"}:
                    extracted_topic = t_args["topic"].strip()

                if t_name == "resolve_platform_faq":
                    res = resolve_platform_faq(topic=t_args.get("topic", ""))
                elif t_name == "fetch_constitutional_article":
                    res = fetch_constitutional_article(
                        article_identifier=t_args.get("article_identifier", ""),
                        session=db_session,
                        r_cache=r_cache,
                    )
                    if res.get("found") and res.get("title"):
                        matched_article_title = res["title"]
                elif t_name == "fetch_issue_dossier":
                    res = fetch_issue_dossier(
                        topic="latest" if digest_mode else (t_args.get("topic", "") or extracted_topic),
                        session=db_session,
                        r_cache=r_cache,
                    )
                elif t_name == "fetch_relevant_pyq":
                    res = fetch_relevant_pyq(
                        topic=t_args.get("topic", "") or extracted_topic,
                        session=db_session,
                        include_verbatim=include_verbatim_mcq,
                        aux_title=matched_article_title,
                        r_cache=r_cache,
                    )
                elif t_name == "fetch_practice_drill_mcq":
                    res = fetch_practice_drill_mcq(
                        topic=t_args.get("topic", "") or extracted_topic,
                        session=db_session,
                        include_verbatim=include_verbatim_mcq,
                    )
                elif t_name == "fetch_daily_press_intelligence":
                    kw = t_args.get("keyword")
                    t_date = t_args.get("target_date")
                    res = fetch_daily_press_intelligence(
                        keyword=kw if kw and kw != "null" else None,
                        target_date=t_date if t_date and t_date != "null" else None,
                        r_cache=r_cache,
                    )
                elif t_name == "search_pib_releases":
                    kw = t_args.get("keyword", "")
                    t_date = t_args.get("target_date")
                    res = search_pib_releases(
                        keyword="latest" if digest_mode else (kw or extracted_topic),
                        target_date=t_date if t_date and t_date != "null" else None,
                        r_cache=r_cache,
                    )
                else:
                    query_val = list(t_args.values())[0] if t_args else extracted_topic
                    res = fetch_issue_dossier(topic=str(query_val), session=db_session, r_cache=r_cache)

                if isinstance(res, dict) and res.get("found"):
                    any_db_hit = True

                tool_results_summary.append(f"Data from {t_name}:\n{json.dumps(res, ensure_ascii=False)}")

        if digest_mode and "fetch_issue_dossier" not in called_names:
            dossier_res = fetch_issue_dossier(topic="latest", session=db_session, r_cache=r_cache)
            tools_used.append("fetch_issue_dossier")
            if dossier_res.get("found"):
                any_db_hit = True
            tool_results_summary.append(f"Data from fetch_issue_dossier:\n{json.dumps(dossier_res, ensure_ascii=False)}")

        if digest_mode and "search_pib_releases" not in called_names:
            pib_res = search_pib_releases(keyword="latest", r_cache=r_cache)
            tools_used.append("search_pib_releases")
            if pib_res.get("found"):
                any_db_hit = True
            tool_results_summary.append(f"Data from search_pib_releases:\n{json.dumps(pib_res, ensure_ascii=False)}")

        if specific_issue_mode and "pib" in request.message.lower() and "search_pib_releases" not in called_names:
            pib_kw = extracted_topic if extracted_topic.lower() not in {"pib", "updates", "governance"} else "governance"
            pib_extra = search_pib_releases(keyword=pib_kw, r_cache=r_cache)
            tools_used.append("search_pib_releases")
            if pib_extra.get("found"):
                any_db_hit = True
            tool_results_summary.append(f"Data from search_pib_releases:\n{json.dumps(pib_extra, ensure_ascii=False)}")

        if deep_explain_mode and "fetch_relevant_pyq" not in called_names:
            pyq_res = fetch_relevant_pyq(
                topic=extracted_topic,
                session=db_session,
                include_verbatim=include_verbatim_mcq,
                aux_title=matched_article_title,
                r_cache=r_cache,
            )
            tools_used.append("fetch_relevant_pyq")
            if pyq_res.get("found"):
                any_db_hit = True
            tool_results_summary.append(
                f"Data from fetch_relevant_pyq:\n{json.dumps(pyq_res, ensure_ascii=False)}"
            )

        if digest_mode:
            clean_text = apply_accuracy_sanity_gate(_format_brief_digest_from_tools(tool_results_summary, ""))
            return ChatResponse(
                status="success",
                response=clean_text,
                tools_used=tools_used,
                is_pro=is_pro,
                quota=quota_info,
            )

        # Step 3: Grounding Mode Context
        if not any_db_hit:
            tools_used.append("verified_constitutional_knowledge_fallback")
            grounding_context_directive = (
                "KNOWLEDGE SOURCE MODE: VERIFIED CONSTITUTIONAL & GS-II MENTOR SYNTHESIS\n"
                "Answer directly and authoritatively as a UPSC CSE GS-II mentor using the verified reference data above "
                "and Indian Constitutional law. Do NOT say 'no PIB release', 'no record in our database', '0 matching PYQs', or 'in summary'. "
                "Do NOT mention PYQ counts unless asked."
            )
        else:
            grounding_context_directive = (
                "KNOWLEDGE SOURCE MODE: DATABASE-GROUNDED SYNTHESIS\n"
                "Anchor your explanation directly in the Retrieved Database Records above, supplemented where helpful "
                "by authoritative Indian Constitutional jurisprudence and the verified reference data without contradicting database figures."
            )

        # Step 4: Conditional Synthesis by Query Mode
        synthesis_messages: List[Dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        if cleaned_history:
            synthesis_messages.extend(cleaned_history)

        verbatim_rule = (
            "The user EXPLICITLY requested a verbatim MCQ. If a verbatim PYQ or drill MCQ was retrieved in the database payload, "
            "include the question stem, options A, B, C, D, correct answer, and explanation. If none exists in the database, state that transparently."
            if include_verbatim_mcq
            else "DO NOT output any verbatim MCQ question text or A/B/C/D options. Report ONLY the exact PYQ counts "
                 "from the database payload (total count, year-wise distribution, and chapter-wise breakdown) and tested conceptual traps."
        )

        if deep_explain_mode:
            optional_verbatim_section = (
                "\n\n📝 VERBATIM PYQ / PRACTICE DRILL (EXPLICITLY REQUESTED):\n"
                "Present the retrieved verbatim question stem, options A, B, C, D, correct answer, and full elimination logic (or note if 0 verbatim MCQs are indexed)."
                if include_verbatim_mcq
                else ""
            )

            synthesis_instruction = (
                f"Retrieved Database Records:\n"
                f"{chr(10).join(sanitize_dossier_text_for_prompt(b) for b in tool_results_summary)}\n\n"
                f"{grounding_context_directive}\n\n"
                f"Aspirant's GS-II Explanation Query:\n"
                f'"{request.message}"\n\n'
                f"EXHAUSTIVE PEDAGOGICAL & PRECISION INSTRUCTIONS:\n"
                f"0. Rely on your own static constitutional knowledge for the explanation; use database data ONLY for PYQ data, while keeping the exact same output structure.\n"
                f"1. Deliver a complete, crystal-clear, masterclass-level breakdown that starts from intuitive layman understanding "
                f"and builds up to granular constitutional clauses, provisos, exceptions, judicial evolution, and Prelims traps.\n"
                f"2. {verbatim_rule}\n"
                f"3. Strictly plain text only: NO asterisks (* or **), NO markdown #, NO tables. Use UPPERCASE for emphasis and '• ' for structured bullets.\n\n"
                f"Organize your response strictly into these sequential sections separated by double line breaks:\n\n"
                f"💡 LAYMAN INTUITION & CORE PURPOSE:\n"
                f"Explain the concept in simple, everyday language first—why the framers created this provision, what problem it solves, and a concrete real-world governance example.\n\n"
                f"📜 CONSTITUTIONAL & STATUTORY ARCHITECTURE (CLAUSE-BY-CLAUSE DETAIL):\n"
                f"Break down the exact Article/Act provisions, operative clauses, mandatory conditions, exceptions, provisos, and key constitutional amendments in full detail.\n\n"
                f"⚖️ INSTITUTIONAL FRICTION, JUDICIAL EVOLUTION & PRELIMS TRAPS:\n"
                f"Analyze landmark Supreme Court interpretations, Executive-Legislature or Centre-State friction, relevant governance linkages, and subtle Prelims elimination traps.\n\n"
                f"📊 UPSC PRELIMS PYQ TREND & FREQUENCY:\n"
                f"If the database payload reports total_pyq_count > 0, state the exact total count, year-wise and chapter-wise breakdown, and conceptual angles tested. If total_pyq_count == 0, keep it to a single concise bullet noting no matching PYQs are recorded for this provision yet, followed by the key conceptual angles UPSC tests (do NOT repeat NOT APPLICABLE across separate bullets)."
                f"{optional_verbatim_section}"
            )
            max_tokens = 6500
        elif specific_issue_mode:
            synthesis_instruction = (
                f"Retrieved Records:\n"
                f"{chr(10).join(sanitize_dossier_text_for_prompt(b) for b in tool_results_summary)}\n\n"
                f"{grounding_context_directive}\n\n"
                f"User's GS-II Issue Query:\n"
                f'"{request.message}"\n\n'
                f"Deliver an authoritative, structured UPSC CSE GS-II mentor analysis in plain text across these sections:\n\n"
                f"EXECUTIVE SNAPSHOT & GS-II SIGNIFICANCE\n"
                f"CONSTITUTIONAL, STATUTORY & POLICY ARCHITECTURE\n"
                f"STRATEGIC & INSTITUTIONAL DIMENSIONS\n"
                f"PRELIMS TRAPS & MAINS VALUE-ADD\n\n"
                f"RULES:\n"
                f"- Do NOT state that PIB/database/repository records are missing or unavailable.\n"
                f"- Do NOT mention PYQ counts unless asked.\n"
                f"- UCC / personal laws are statutory/legislative subjects linked to Article 44 (NOT a constitutional amendment under Article 368 unless amending the Constitution itself); do NOT equate tribunals with contempt of court under Article 215 or the Contempt of Courts Act, 1971.\n"
                f"- Keep bullets concise and complete so the final sentence finishes cleanly without truncation.\n"
                f"- Strictly plain text only: NO asterisks (* or **), NO markdown #, NO tables. Use UPPERCASE for emphasis and '• ' for bullets."
            )
            max_tokens = 3800
        else:
            synthesis_instruction = (
                f"Retrieved Database Records:\n"
                f"{chr(10).join(sanitize_dossier_text_for_prompt(b) for b in tool_results_summary)}\n\n"
                f"{grounding_context_directive}\n\n"
                f"User's Query:\n"
                f'"{request.message}"\n\n'
                f"STRICT DIRECT-ANSWER INSTRUCTIONS:\n"
                f"1. Answer the user's exact question directly in your very first sentence in a complete, clear, layman-accessible yet legally precise manner.\n"
                f"2. DO NOT use the 4-section deep explanation template (no Layman Intuition / Constitutional Architecture headers) because this is a targeted follow-up, platform FAQ, news lookup, or point query.\n"
                f"3. {verbatim_rule}\n"
                f"4. Strictly plain text only: NO asterisks (* or **), NO markdown #, NO tables. Use '• ' for bullets and double line breaks between paragraphs."
            )
            max_tokens = 4000

        synthesis_messages.append({"role": "user", "content": synthesis_instruction})

        def _gemini_synth_kwargs(model_slug: str) -> Dict[str, Any]:
            return {
                "model": model_slug,
                "messages": synthesis_messages,
                "temperature": 0.1,
                "max_completion_tokens": max_tokens,
            }

        final_resp = _invoke_gemini_chat(_gemini_synth_kwargs)
        raw_text = final_resp.choices[0].message.content or ""
        clean_text = apply_accuracy_sanity_gate(clean_plain_text(raw_text))

        return ChatResponse(
            status="success",
            response=clean_text if clean_text else "Analysis completed.",
            tools_used=tools_used,
            is_pro=is_pro,
            quota=quota_info,
        )

    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Agent reasoning error: {str(e)}",
        )


# ------------------------------------------------------------------------------
# 8. Dedicated Endpoints (/static, /current-affairs, /platform + /chat)
# ------------------------------------------------------------------------------
@router.post("/static", response_model=ChatResponse)
def handle_static_polity_chat(
    request: ChatRequest,
    db_session: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    return _execute_mode_chat("static", request, db_session, r_cache)


@router.post("/current-affairs", response_model=ChatResponse)
def handle_current_affairs_chat(
    request: ChatRequest,
    db_session: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    return _execute_mode_chat("current_affairs", request, db_session, r_cache)


@router.post("/platform", response_model=ChatResponse)
def handle_platform_chat(
    request: ChatRequest,
    db_session: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    return _execute_mode_chat("platform", request, db_session, r_cache)


@router.post("/chat", response_model=ChatResponse)
def handle_agent_chat(
    request: ChatRequest,
    db_session: Session = Depends(get_db),
    r_cache=Depends(get_redis_cache),
):
    return _execute_mode_chat("auto", request, db_session, r_cache)