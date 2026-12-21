import os
import re
import time
import json
import logging
import itertools
from typing import Optional, List, Any, Dict
from dotenv import load_dotenv

from pydantic import BaseModel, Field
from openai import OpenAI, RateLimitError, APIError, APITimeoutError

from src.storage.minio_client import NewspaperStorage
from src.classifiers.editorial_classifier import countdown_sleep

load_dotenv()
logger = logging.getLogger(__name__)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
MAX_OUTPUT_TOKENS = 8192


class NvidiaKeyRotator:
    """Manages round-robin rotation across multiple NVIDIA API keys with per-key cooldowns."""

    def __init__(self, base_url: str = NVIDIA_BASE_URL, cooldown_sec: float = 30.0):
        keys: List[str] = []
        env_keys = os.getenv("NVIDIA_API_KEYS", "")
        if env_keys:
            keys.extend([k.strip() for k in env_keys.split(",") if k.strip()])

        single_key = os.getenv("NVIDIA_API_KEY")
        if single_key and single_key.strip() not in keys:
            keys.append(single_key.strip())

        idx = 1
        while True:
            numbered_key = os.getenv(f"NVIDIA_API_KEY_{idx}")
            if numbered_key and numbered_key.strip() not in keys:
                keys.append(numbered_key.strip())
                idx += 1
            else:
                break

        if not keys:
            raise ValueError(
                "No NVIDIA API keys found in .env (set NVIDIA_API_KEY or NVIDIA_API_KEYS)"
            )

        self.keys = keys
        self.base_url = base_url
        self.cooldown_sec = cooldown_sec
        self._blocked_until: Dict[str, float] = {}
        self._pool = itertools.cycle(keys)
        self.clients = {
            k: OpenAI(
                base_url=self.base_url,
                api_key=k,
                timeout=180.0,
                max_retries=0,
            )
            for k in keys
        }
        logger.info("NvidiaKeyRotator initialized with %d active NVIDIA key(s).", len(self.keys))

    def mark_rate_limited(self, key: str, cooldown: Optional[float] = None):
        wait = self.cooldown_sec if cooldown is None else cooldown
        self._blocked_until[key] = time.monotonic() + wait

    def get_next_client(self) -> tuple[str, OpenAI, float]:
        now = time.monotonic()
        earliest_wait = 0.0
        for _ in range(len(self.keys)):
            key = next(self._pool)
            unblock_at = self._blocked_until.get(key, 0.0)
            if now >= unblock_at:
                return key, self.clients[key], 0.0
            rem = unblock_at - now
            if earliest_wait == 0.0 or rem < earliest_wait:
                earliest_wait = rem

        key = next(self._pool)
        return key, self.clients[key], max(1.0, earliest_wait)


# ==============================================================================
# 1. 6-LAYER PHD / UPSC EXPERT SCHEMA
# ==============================================================================

class DialecticalDimension(BaseModel):
    dimension: str = Field(description="Name of constitutional dimension.")
    argument: str = Field(description="Scholarly argument using precise constitutional terminology.")
    substantiation: str = Field(description="Supreme Court precedents, constitutional articles, committee reports, or conventions.")


class PrelimsTrapStatement(BaseModel):
    statement: str = Field(description="Rigorous Prelims statement crafted with a classic UPSC conceptual trap.")
    is_correct: bool = Field(description="True or False.")
    trap_mechanism: str = Field(description="Classification of trap.")
    explanation: str = Field(description="Authoritative legal rationale citing constitutional text, doctrine, or statute.")


class BackwardLinkages(BaseModel):
    articles_and_schedules: List[str] = Field(default_factory=list)
    landmark_judgments: List[str] = Field(default_factory=list)
    commissions_and_committees: List[str] = Field(default_factory=list)
    constitutional_doctrines: List[str] = Field(default_factory=list)


class MainsFramework(BaseModel):
    mains_probable_question: str = Field(description="UPSC CSE Mains GS-II question (15 Marks, 250 Words).")
    introduction_hook: str = Field(description="Constitutional anchor, doctrine, or context.")
    body_architecture: str = Field(description="Key structural headings and balance required.")
    way_forward_and_reforms: str = Field(description="Concrete administrative, statutory, or judicial remedies.")


class PhDLevelPolityAnalysis(BaseModel):
    headline: str
    chapter_name: str
    issue_framing: str
    backward_linkages: BackwardLinkages
    thesis_affirmative: List[DialecticalDimension]
    antithesis_critique: List[DialecticalDimension]
    edge_case_and_unintended_consequences: str
    prelims_edge_traps: List[PrelimsTrapStatement]
    mains_framework: MainsFramework
    aspirant_blindspot: str


# ==============================================================================
# 2. HARDENED SYSTEM & USER PROMPTS
# ==============================================================================

SCHEMA_TEMPLATE_STR = """{
  "headline": "<Crisp, authoritative UPSC GS-II headline capturing the core constitutional or institutional friction>",
  "chapter_name": "<Most accurate Laxmikanth 8th Edition chapter title matching the core constitutional/governance issue>",
  "issue_framing": "<75 to 88 complete words framing the constitutional/statutory tension, institutional stakes, and UPSC GS-II relevance>",
  "backward_linkages": {
    "articles_and_schedules": ["Article ...", "Seventh Schedule ... (List I/II/III Entry ...)"],
    "landmark_judgments": ["Case Name v. Union of India (Year)"],
    "commissions_and_committees": ["Sarkaria Commission / Punchhi Commission / 2nd ARC / Law Commission Report No. ..."],
    "constitutional_doctrines": ["Doctrine of Pith and Substance / Basic Structure / Harmonious Construction"]
  },
  "thesis_affirmative": [
    {"dimension": "...", "argument": "...", "substantiation": "..."},
    {"dimension": "...", "argument": "...", "substantiation": "..."}
  ],
  "antithesis_critique": [
    {"dimension": "...", "argument": "...", "substantiation": "..."},
    {"dimension": "...", "argument": "...", "substantiation": "..."}
  ],
  "edge_case_and_unintended_consequences": "<2 to 3 complete sentences detailing subtle second-order institutional or statutory nuances>",
  "prelims_edge_traps": [
    {"statement": "...", "is_correct": false, "trap_mechanism": "...", "explanation": "..."},
    {"statement": "...", "is_correct": true, "trap_mechanism": "...", "explanation": "..."},
    {"statement": "...", "is_correct": false, "trap_mechanism": "...", "explanation": "..."}
  ],
  "mains_framework": {
    "mains_probable_question": "<15-mark GS-II question starting with 'Critically examine', 'Evaluate', or 'Discuss'>",
    "introduction_hook": "<1-2 sentences opening with exact constitutional articles or doctrine>",
    "body_architecture": "<Structured sub-headings covering constitutional/statutory framework, affirmative rationale, critiques, and balance>",
    "way_forward_and_reforms": "<Actionable UPSC Mains reforms grounded in commissions and statutory guardrails>"
  },
  "aspirant_blindspot": "Standard Aspirant writes: ... Expert Examination Candidate writes: ..."
}"""

EXPERT_POLITY_SYSTEM_PROMPT = f"""You are a distinguished Constitutional Scholar, UPSC CSE GS-II Chief Examiner, and Senior Legal Arbiter.
Produce publication-grade UPSC CSE GS-II analytical notes grounded strictly in the provided article and verified Indian Polity law.

CRITICAL RULES:
1. OUTPUT: Return ONLY a single valid JSON object. No markdown fences, no commentary.
2. EXACT ARRAY COUNTS: Exactly 2 items in `thesis_affirmative`, exactly 2 items in `antithesis_critique`, and exactly 3 items in `prelims_edge_traps`.
3. TRAP BALANCE: In `prelims_edge_traps`, include at least 1 `is_correct: true` statement and at least 1 `is_correct: false` statement.
4. WORD BUDGET: `issue_framing` must be 75-88 words and end with a complete sentence (never mid-clause).
5. FACTUAL & DOCTRINAL HYGIENE:
   - Never cite a case judgment unless it directly relates to the constitutional/statutory issue.
   - Distinguish existing constitutional mandates (e.g., Articles 243D/243T under Parts IX/IXA) from pending bills or statutory rules.
   - Distinguish executive agreements/MOUs, Article 73 executive power, and Article 253 parliamentary legislation accurately.
   - Never use bracket placeholders like "[...]".

JSON SCHEMA TEMPLATE:
{SCHEMA_TEMPLATE_STR}"""

ANALYSIS_USER_PROMPT_TEMPLATE = """Evaluate this news article under the Indian Polity and Governance (UPSC GS-II) syllabus:
CHAPTER: {chapter_name} (Laxmikanth 8th Edition)
PUBLICATION: {publication} | CATEGORY: {category}
ARTICLE TITLE: {title}

RAW ARTICLE TEXT:
{article_text}

Output strictly valid JSON matching the exact schema."""


def _strip_fences(raw_content: str) -> str:
    text = (raw_content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    return text


def _extract_json_object(raw_content: str) -> str:
    text = _strip_fences(raw_content)
    start = text.find("{")
    if start == -1:
        return ""
    in_string = False
    escape = False
    depth = 0
    end_idx = -1
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end_idx = i
                    break
    return text[start:end_idx + 1] if end_idx != -1 else text[start:]


def _repair_truncated_json(fragment: str) -> str:
    s = fragment.strip()
    if not s:
        return ""
    in_string = False
    escape = False
    stack: List[str] = []
    for ch in s:
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if not in_string:
            if ch == "{":
                stack.append("}")
            elif ch == "[":
                stack.append("]")
            elif ch in ("}", "]") and stack and stack[-1] == ch:
                stack.pop()
    if in_string:
        s += '"'
    s = re.sub(r",\s*([\]}])", r"\1", s)
    s = re.sub(r",\s*$", "", s)
    s = re.sub(r":\s*$", ": null", s)
    if stack:
        s += "".join(reversed(stack))
    return s


def _clean_framing_sentence(text: str, max_words: int = 88) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    words = cleaned.split()
    if len(words) > max_words:
        trimmed = " ".join(words[:max_words])
        last_punct = max(trimmed.rfind("."), trimmed.rfind("!"), trimmed.rfind("?"))
        if last_punct >= int(len(trimmed) * 0.6):
            cleaned = trimmed[:last_punct + 1]
        else:
            cleaned = re.sub(r"[,;:\-\s]+$", "", trimmed) + "."
    return cleaned


def _normalize_analysis(
    data: Dict[str, Any],
    chapter_name: str,
    title: str,
) -> PhDLevelPolityAnalysis:
    bl_raw = data.get("backward_linkages") if isinstance(data.get("backward_linkages"), dict) else {}

    def _str_list(val: Any, fallback: List[str]) -> List[str]:
        if isinstance(val, list) and val:
            out = [str(x).strip() for x in val if isinstance(x, (str, int, float)) and str(x).strip()]
            return out if out else fallback
        return fallback

    backward_linkages = BackwardLinkages(
        articles_and_schedules=_str_list(bl_raw.get("articles_and_schedules"), ["Article 246", "Seventh Schedule"]),
        landmark_judgments=_str_list(bl_raw.get("landmark_judgments"), ["S.R. Bommai v. Union of India (1994)"]),
        commissions_and_committees=_str_list(bl_raw.get("commissions_and_committees"), ["Sarkaria Commission", "Punchhi Commission"]),
        constitutional_doctrines=_str_list(bl_raw.get("constitutional_doctrines"), ["Pith and Substance", "Federalism"]),
    )

    def _dims(val: Any, prefix: str) -> List[DialecticalDimension]:
        items: List[DialecticalDimension] = []
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    dim = str(entry.get("dimension") or f"{prefix} Dimension").strip()
                    arg = str(entry.get("argument") or "").strip()
                    sub = str(entry.get("substantiation") or "").strip()
                    if dim and arg:
                        items.append(
                            DialecticalDimension(
                                dimension=dim,
                                argument=arg,
                                substantiation=sub or "Relevant Constitutional Articles, statutes, and judicial precedents.",
                            )
                        )
        while len(items) < 2:
            idx = len(items) + 1
            items.append(
                DialecticalDimension(
                    dimension=f"{prefix} Aspect {idx}",
                    argument=f"Examines {title[:80]} through constitutional competence, accountability, and federal balance.",
                    substantiation="Relevant Constitutional Articles, Seventh Schedule entries, and Supreme Court jurisprudence.",
                )
            )
        return items[:2]

    traps: List[PrelimsTrapStatement] = []
    raw_traps = data.get("prelims_edge_traps")
    if isinstance(raw_traps, list):
        for t in raw_traps:
            if isinstance(t, dict) and t.get("statement"):
                traps.append(
                    PrelimsTrapStatement(
                        statement=str(t["statement"]).strip(),
                        is_correct=bool(t.get("is_correct", False)),
                        trap_mechanism=str(t.get("trap_mechanism") or "Constitutional vs Statutory").strip(),
                        explanation=str(t.get("explanation") or "Evaluated against constitutional text and statutory scope.").strip(),
                    )
                )
    while len(traps) < 3:
        n = len(traps) + 1
        traps.append(
            PrelimsTrapStatement(
                statement=f"Statement {n} on '{title[:70]}' tests Union versus State legislative and executive competence.",
                is_correct=(n == 2),
                trap_mechanism="Union vs State List",
                explanation="Legislative and executive competence follows the Seventh Schedule and enabling statutory provisions.",
            )
        )
    traps = traps[:3]
    if all(t.is_correct for t in traps):
        traps[-1].is_correct = False
    elif not any(t.is_correct for t in traps):
        traps[1].is_correct = True

    mf_raw = data.get("mains_framework") if isinstance(data.get("mains_framework"), dict) else {}
    mains = MainsFramework(
        mains_probable_question=str(
            mf_raw.get("mains_probable_question")
            or f"Critically examine the constitutional, institutional, and governance dimensions surrounding '{title[:90]}'."
        ).strip(),
        introduction_hook=str(
            mf_raw.get("introduction_hook")
            or f"Contextualize '{title[:80]}' within {chapter_name} and constitutional governance principles."
        ).strip(),
        body_architecture=str(
            mf_raw.get("body_architecture")
            or "Analyze constitutional & statutory mandates, federal/institutional friction, and citizen/rights impacts."
        ).strip(),
        way_forward_and_reforms=str(
            mf_raw.get("way_forward_and_reforms")
            or "Recommend transparent statutory guardrails, institutional coordination, and periodic review mechanisms."
        ).strip(),
    )

    issue_framing = _clean_framing_sentence(
        str(
            data.get("issue_framing")
            or f"This development under {chapter_name} raises core questions of constitutional authority, statutory execution, federal balance, and public accountability in Indian governance."
        ),
        max_words=88,
    )

    return PhDLevelPolityAnalysis(
        headline=str(data.get("headline") or f"Constitutional & Governance Analysis: {title[:110]}").strip(),
        chapter_name=str(data.get("chapter_name") or chapter_name).strip(),
        issue_framing=issue_framing,
        backward_linkages=backward_linkages,
        thesis_affirmative=_dims(data.get("thesis_affirmative"), "Affirmative"),
        antithesis_critique=_dims(data.get("antithesis_critique"), "Critical"),
        edge_case_and_unintended_consequences=str(
            data.get("edge_case_and_unintended_consequences")
            or "Overlapping administrative jurisdictions and judicial scrutiny over executive discretion can create compliance friction."
        ).strip(),
        prelims_edge_traps=traps,
        mains_framework=mains,
        aspirant_blindspot=re.sub(
            r"\[([^\]]+)\]",
            r"\1",
            str(
                data.get("aspirant_blindspot")
                or "Standard Aspirant writes: Summarizes surface news facts. Expert Examination Candidate writes: Links Articles, Seventh Schedule entries, statutory rules, and judicial doctrines."
            ).strip(),
        ),
    )


def _is_low_quality_analysis(analysis: PhDLevelPolityAnalysis) -> bool:
    framing = analysis.issue_framing.strip()
    if len(framing.split()) < 45 or framing.endswith(("and.", "or.", "of.", "the.")):
        return True
    if any(t.statement.startswith("Statement 1 on '") for t in analysis.prelims_edge_traps):
        return True
    return False


# ==============================================================================
# 3. SYNTHESIS ENGINE
# ==============================================================================

class DailyPolitySynthesizer:
    def __init__(
        self,
        model: str = DEFAULT_NVIDIA_MODEL,
        base_url: str = NVIDIA_BASE_URL,
    ):
        self.storage = NewspaperStorage()
        self.rotator = NvidiaKeyRotator(base_url=base_url)
        self.model = model

    @staticmethod
    def _extract_candidate_text(message) -> str:
        content = getattr(message, "content", None)
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [
                str(p["text"]) if isinstance(p, dict) and p.get("text") else str(getattr(p, "text", ""))
                for p in content
            ]
            joined = "\n".join(x for x in parts if x.strip())
            if joined:
                return joined
        return ""

    def _parse_analysis(self, raw_text: str, chapter_name: str, title: str) -> PhDLevelPolityAnalysis:
        cleaned = _extract_json_object(raw_text)
        if not cleaned.strip():
            raise ValueError("Empty JSON object in model output")

        for candidate in (cleaned, _repair_truncated_json(cleaned)):
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    return _normalize_analysis(obj, chapter_name=chapter_name, title=title)
            except Exception:
                continue
        raise ValueError("Unparseable JSON output")

    def _invoke_nvidia(self, client: OpenAI, prompt: str, chapter_name: str, title: str) -> PhDLevelPolityAnalysis:
        completion = client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": EXPERT_POLITY_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=MAX_OUTPUT_TOKENS,
            response_format={"type": "json_object"},
            extra_body={"reasoning_effort": "none"},
        )
        choice = completion.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        raw_text = self._extract_candidate_text(choice.message)
        if not raw_text.strip():
            raise ValueError(f"Empty model output (finish_reason={finish_reason})")

        analysis = self._parse_analysis(raw_text, chapter_name=chapter_name, title=title)
        if _is_low_quality_analysis(analysis):
            raise ValueError(f"Low-quality/truncated output (finish_reason={finish_reason})")
        return analysis

    def synthesize_analysis(
        self,
        chapter_name: str,
        pub: str,
        cat: str,
        title: str,
        text: str,
        allow_fallback: bool = False,
    ) -> Optional[PhDLevelPolityAnalysis]:
        prompt = ANALYSIS_USER_PROMPT_TEMPLATE.format(
            chapter_name=chapter_name,
            publication=pub,
            category=cat,
            title=title,
            article_text=text[:8500],
        )

        max_attempts = max(3, len(self.rotator.keys) * 3)
        last_err: Optional[Exception] = None

        for attempt in range(max_attempts):
            key, client, wait_sec = self.rotator.get_next_client()
            if wait_sec > 0:
                time.sleep(min(wait_sec, 10.0))
            key_preview = f"...{key[-6:]}"
            try:
                return self._invoke_nvidia(client, prompt, chapter_name=chapter_name, title=title)
            except RateLimitError as e:
                last_err = e
                self.rotator.mark_rate_limited(key, cooldown=30.0)
                logger.warning("Rate limited on %s (%d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.0)
            except APITimeoutError as e:
                last_err = e
                self.rotator.mark_rate_limited(key, cooldown=20.0)
                logger.warning("Timeout on %s (%d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.5)
            except APIError as e:
                last_err = e
                logger.warning("APIError on %s (%d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.5)
            except Exception as e:
                last_err = e
                logger.warning("Synthesis error on %s (%d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.0)

        logger.error("Synthesis failed after %d attempts: %s", max_attempts, last_err)
        if allow_fallback:
            return _normalize_analysis({}, chapter_name=chapter_name, title=title)
        return None

    def run_synthesis(
        self,
        target_date: Optional[str] = None,
        limit: Optional[int] = None,
        cooldown_seconds: int = 4,
        skip_fallback: bool = True,
    ):
        print("=" * 80)
        print("STARTING PHD-LEVEL POLITY SMART NOTE SYNTHESIZER")
        print(f"Bucket: {self.storage.bucket} | Model: {self.model} | SkipFallback: {skip_fallback}")
        print("=" * 80)

        all_objects = self.storage.list_objects(prefix="daily_press/")
        classified_keys = [k for k in all_objects if "/classified/" in k and k.endswith(".json")]
        if target_date:
            classified_keys = [k for k in classified_keys if f"/{target_date}/" in k]
        classified_keys.sort()

        unprocessed_keys = []
        for c_key in classified_keys:
            smart_note_key = c_key.replace("/classified/", "/smart_notes/").replace(".json", "")
            parts = smart_note_key.split("/")
            parts[-1] = f"smart_notes_{parts[-1]}.json"
            if not self.storage.object_exists("/".join(parts)):
                unprocessed_keys.append(c_key)

        print(f"Articles pending smart note synthesis: {len(unprocessed_keys)}\n")
        synthesized = 0
        skipped_failed = 0

        for c_key in unprocessed_keys:
            if limit and synthesized >= limit:
                break

            payload = self.storage.get_json(c_key)
            if not payload:
                continue

            article_id = payload.get("article_id") or c_key.split("/")[-1].replace(".json", "")
            title = payload.get("title", "")
            pub = payload.get("publication", "the_hindu")
            cat = payload.get("category", "national")
            text = payload.get("full_article", "")
            iso_date = payload.get("article_date") or payload.get("published_date") or "2026-12-21"
            chapter_name = payload.get("classification", {}).get("chapter_name") or "Constitutional Framework"
            daily_smart_note_key = f"daily_press/{pub}/{iso_date}/{cat}/smart_notes/smart_notes_{article_id}.json"

            if self.storage.object_exists(daily_smart_note_key):
                continue

            print(f"\n[{iso_date}] Synthesizing: {title[:55]}... ({pub}/{cat})")
            intel = self.synthesize_analysis(
                chapter_name=chapter_name,
                pub=pub,
                cat=cat,
                title=title,
                text=text,
                allow_fallback=not skip_fallback,
            )
            if intel is None:
                skipped_failed += 1
                print(f"     [SKIPPED - NO STUB SAVED] {article_id}")
                continue

            smart_note_payload = {
                "article_id": article_id,
                "publication": pub,
                "category": cat,
                "article_date": iso_date,
                "chapter_name": chapter_name,
                "title": title,
                "url": payload.get("url", ""),
                "published_at": payload.get("published_at_ist") or payload.get("published_at", ""),
                "scraped_at": payload.get("scraped_at", ""),
                **intel.model_dump(),
            }
            self.storage.put_json(daily_smart_note_key, smart_note_payload)
            print(f"     [✓ SAVED FEED] -> {daily_smart_note_key}")
            synthesized += 1

            if cooldown_seconds > 0:
                countdown_sleep(cooldown_seconds)

        print("\n" + "=" * 80)
        print(f"COMPLETE | Synthesized: {synthesized} | Skipped (No Stub): {skipped_failed}")
        print("=" * 80)


if __name__ == "__main__":
    synthesizer = DailyPolitySynthesizer()
    synthesizer.run_synthesis(
        target_date="2026-12-21",
        limit=None,
        cooldown_seconds=4,
        skip_fallback=True,
    )
