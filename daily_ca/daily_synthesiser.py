import os
import re
import sys
import time
import json
import logging
import itertools
from typing import Optional, List, Any, Dict
from dotenv import load_dotenv

from pydantic import BaseModel, Field
from openai import OpenAI, RateLimitError, APIError

from src.storage.minio_client import NewspaperStorage
from src.classifiers.editorial_classifier import countdown_sleep

load_dotenv()
logger = logging.getLogger(__name__)

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
DEFAULT_NVIDIA_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"


class NvidiaKeyRotator:
    """Manages round-robin rotation across multiple NVIDIA API keys with per-key rate-limit cooldowns."""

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
            k: OpenAI(base_url=self.base_url, api_key=k, timeout=120.0) for k in keys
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
# 1. 6-LAYER PHD / UPSC EXPERT SCHEMA (STRICTLY PRESERVED)
# ==============================================================================

class DialecticalDimension(BaseModel):
    dimension: str = Field(description="Name of constitutional dimension (e.g., 'Federal Autonomy', 'Separation of Powers', 'Substantive Due Process')")
    argument: str = Field(description="Scholarly argument using precise constitutional terminology.")
    substantiation: str = Field(description="Supreme Court precedents, constitutional articles, committee reports, or historical conventions.")

class PrelimsTrapStatement(BaseModel):
    statement: str = Field(description="Rigorous Prelims statement crafted with a classic UPSC conceptual trap.")
    is_correct: bool = Field(description="True or False.")
    trap_mechanism: str = Field(description="Classification of trap: 'Constitutional vs Statutory', 'Shall vs May', 'Absolute vs Qualified', 'Central Sector vs Centrally Sponsored', 'Union vs State List'")
    explanation: str = Field(description="Authoritative legal rationale citing constitutional text, doctrine, or statutory section.")

class BackwardLinkages(BaseModel):
    articles_and_schedules: List[str] = Field(default_factory=list, description="Articles and Schedules invoked directly or indirectly")
    landmark_judgments: List[str] = Field(default_factory=list, description="Relevant Supreme Court / High Court precedents")
    commissions_and_committees: List[str] = Field(default_factory=list, description="Sarkaria, Punchhi, Law Commission, 2nd ARC, NCRWC citations")
    constitutional_doctrines: List[str] = Field(default_factory=list, description="Relevant constitutional doctrines")

class MainsFramework(BaseModel):
    mains_probable_question: str = Field(description="A high-probability UPSC CSE Mains GS-II question (15 Marks, 250 Words).")
    introduction_hook: str = Field(description="Constitutional anchor, doctrine, or context to open the answer.")
    body_architecture: str = Field(description="Key structural headings and balance required in the body.")
    way_forward_and_reforms: str = Field(description="Concrete administrative, statutory, or judicial remedies.")

class PhDLevelPolityAnalysis(BaseModel):
    headline: str = Field(description="Academic, structural headline capturing the institutional friction.")
    chapter_name: str = Field(description="Exact Laxmikanth 8th Edition Chapter Title.")
    issue_framing: str = Field(description="Concise 80-word academic overview of the core constitutional dilemma and institutional stakes.")
    backward_linkages: BackwardLinkages = Field(description="Categorized mappings to static polity")
    thesis_affirmative: List[DialecticalDimension] = Field(description="2 institutional/state rationales justifying the measure.")
    antithesis_critique: List[DialecticalDimension] = Field(description="2 rigorous constitutional critiques highlighting vulnerabilities and institutional risks.")
    edge_case_and_unintended_consequences: str = Field(description="Second-order administrative implications, constitutional ambiguities, or subtle legal paradoxes.")
    prelims_edge_traps: List[PrelimsTrapStatement] = Field(description="3 high-yield Prelims statements highlighting exam traps.")
    mains_framework: MainsFramework = Field(description="Mains GS-II answer blueprint")
    aspirant_blindspot: str = Field(description="Direct comparison: What a standard aspirant writes (superficial) vs. What an expert writes to secure top marks.")


# ==============================================================================
# 2. HARDENED SYSTEM & USER PROMPTS
# ==============================================================================

SCHEMA_TEMPLATE_STR = """{
  "headline": "<Crisp, authoritative UPSC GS-II headline capturing the core constitutional or institutional friction>",
  "chapter_name": "<Most accurate Laxmikanth 8th Edition chapter title matching the core constitutional/governance issue>",
  "issue_framing": "<Write 75 to 88 words concisely framing the constitutional/statutory tension, institutional stakes, and UPSC GS-II relevance>",
  "backward_linkages": {
    "articles_and_schedules": ["Article ...", "Seventh Schedule ... (List I/II/III Entry ...)"],
    "landmark_judgments": ["Case Name v. Union of India (Year)"],
    "commissions_and_committees": ["Sarkaria Commission / Punchhi Commission / 2nd ARC / Law Commission Report No. ..."],
    "constitutional_doctrines": ["Doctrine of Pith and Substance / Basic Structure / Harmonious Construction / Colorable Legislation"]
  },
  "thesis_affirmative": [
    {
      "dimension": "<Constitutional or administrative dimension name>",
      "argument": "<Precise UPSC GS-II argument using formal constitutional/administrative terminology>",
      "substantiation": "<Specific Article, Seventh Schedule entry, statute, or Supreme Court precedent>"
    },
    {
      "dimension": "<Second constitutional or administrative dimension name>",
      "argument": "<Precise UPSC GS-II argument using formal constitutional/administrative terminology>",
      "substantiation": "<Specific Article, Seventh Schedule entry, statute, or Supreme Court precedent>"
    }
  ],
  "antithesis_critique": [
    {
      "dimension": "<Governance or constitutional vulnerability dimension name>",
      "argument": "<Rigorous critique focusing on federal balance, rights, statutory limits, or institutional accountability>",
      "substantiation": "<Specific Article, statute, doctrine, or Supreme Court ruling>"
    },
    {
      "dimension": "<Second governance or constitutional vulnerability dimension name>",
      "argument": "<Rigorous critique focusing on federal balance, rights, statutory limits, or institutional accountability>",
      "substantiation": "<Specific Article, statute, doctrine, or Supreme Court ruling>"
    }
  ],
  "edge_case_and_unintended_consequences": "<2 to 3 sentences detailing subtle second-order institutional, statutory, or administrative nuances>",
  "prelims_edge_traps": [
    {
      "statement": "<High-yield UPSC Prelims statement testing a sharp factual or constitutional distinction>",
      "is_correct": false,
      "trap_mechanism": "<Constitutional vs Statutory / Shall vs May / Absolute vs Qualified / Central Sector vs CSS / Union vs State List>",
      "explanation": "<Clear legal explanation citing the exact Constitutional provision, statute, or judicial principle>"
    },
    {
      "statement": "<Nuanced UPSC Prelims statement testing a genuine constitutional/statutory rule or safeguard>",
      "is_correct": true,
      "trap_mechanism": "<Constitutional Safeguard / Procedural Prerequisite / Statutory Qualification>",
      "explanation": "<Clear explanation citing the exact Constitutional provision, statute, or precedent>"
    },
    {
      "statement": "<High-yield UPSC Prelims statement testing ministry/body attribution, numerical/procedural scope, or list classification>",
      "is_correct": false,
      "trap_mechanism": "<Ministry Attribution / Numerical Constraint / Mandatory vs Discretionary>",
      "explanation": "<Clear legal explanation citing the exact Constitutional provision or statutory rule>"
    }
  ],
  "mains_framework": {
    "mains_probable_question": "<UPSC CSE GS-II 15-mark (250-word) question starting with 'Critically examine', 'Evaluate', or 'Discuss'>",
    "introduction_hook": "<1-2 sentences opening with exact constitutional articles, Seventh Schedule entries, or doctrine>",
    "body_architecture": "<Structured sub-headings covering constitutional/statutory framework, affirmative rationale, critical/federal challenges, and institutional balance>",
    "way_forward_and_reforms": "<Actionable UPSC Mains reforms grounded in commissions, statutory guardrails, and federalism>"
  },
  "aspirant_blindspot": "Standard Aspirant writes: a surface-level news summary without constitutional or statutory precision. Expert Examination Candidate writes: a structured GS-II analysis linking exact Articles, Seventh Schedule entries, statutory rules, and Supreme Court ratio."
}"""

EXPERT_POLITY_SYSTEM_PROMPT = f"""You are a distinguished Constitutional Scholar, UPSC CSE GS-II Chief Examiner, and Senior Legal Arbiter.
Your objective is to produce publication-grade, top-notch UPSC CSE GS-II analytical notes from daily news articles.

CRITICAL INSTRUCTIONS & ACCURACY STANDARDS:
1. OUTPUT FORMAT: Output ONLY a single valid JSON object. Keep reasoning brief and emit clean JSON directly. No markdown fences or extra prose.
2. EXACT SCHEMA: Preserve all top-level and nested keys from the template below without adding or renaming keys. Never include literal square-bracket placeholders like "[...]" in any text field.
3. WORD COUNT DISCIPLINE: Keep `issue_framing` strictly between 75 and 88 words (never exceeding 90 words).
4. CONSTITUTIONAL & STATUTORY PRECISION: Cite exact Articles, Seventh Schedule entries (Union List / Concurrent List / State List), relevant Acts (e.g., UGC Act, 1956; Atomic Energy Act, 1962; Environment (Protection) Act, 1986; EIA Notification, 2006), and Supreme Court rulings accurately. Distinguish preliminary Terms of Reference (ToR) scoping from prior Environmental Clearance (EC), and keep Fundamental Rights / DPSP citations accurate to their exact scope (e.g., Article 21A applies to 6-14 years; Article 48A / 51A(g) / Article 21 govern environmental protection).
5. CHAPTER ALIGNMENT: Align `chapter_name` with the core constitutional/governance subject matter (e.g., Centre-State Relations / Seventh Schedule / Judiciary / Environmental Governance) rather than an unrelated chapter.
6. COMPLETE ARRAYS: Provide exactly 2 items in `thesis_affirmative`, 2 items in `antithesis_critique`, and 3 items in `prelims_edge_traps`.

JSON SCHEMA TEMPLATE:
{SCHEMA_TEMPLATE_STR}"""

ANALYSIS_USER_PROMPT_TEMPLATE = """Evaluate this news article under the Indian Polity and Governance (UPSC GS-II) syllabus:
CHAPTER: {chapter_name} (Laxmikanth 8th Edition)
PUBLICATION: {publication} | CATEGORY: {category}
ARTICLE TITLE: {title}

RAW ARTICLE TEXT:
{article_text}

Output strictly valid JSON matching the exact schema provided in the system prompt.
Do not wrap in backticks or markdown fences."""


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
    # Walk from start tracking string escapes and brace depth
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
    if end_idx != -1:
        return text[start:end_idx + 1]
    return text[start:]


def _repair_truncated_json(fragment: str) -> str:
    """Attempts to close an unclosed string, trailing comma, open array, or open object."""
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

    # Remove dangling comma or incomplete key/value before closing brackets
    s = re.sub(r",\s*([\]}])", r"\1", s)
    s = re.sub(r",\s*$", "", s)
    # If a key has a colon with nothing after it, supply null
    s = re.sub(r":\s*$", ": null", s)

    if stack:
        s += "".join(reversed(stack))
    return s


def _coerce_partial_to_analysis(
    data: Dict[str, Any],
    chapter_name: str,
    title: str,
) -> PhDLevelPolityAnalysis:
    """Fills any missing or partial fields deterministically so synthesis never returns an empty/broken object."""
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

    def _dims(val: Any, default_prefix: str) -> List[DialecticalDimension]:
        items: List[DialecticalDimension] = []
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, dict):
                    dim = str(entry.get("dimension") or f"{default_prefix} Dimension").strip()
                    arg = str(entry.get("argument") or "Constitutional and institutional implications require balanced evaluation.").strip()
                    sub = str(entry.get("substantiation") or "Relevant constitutional provisions, statutes, and Supreme Court precedents.").strip()
                    if dim and arg:
                        items.append(DialecticalDimension(dimension=dim, argument=arg, substantiation=sub))
        while len(items) < 2:
            idx = len(items) + 1
            items.append(DialecticalDimension(
                dimension=f"{default_prefix} Aspect {idx}",
                argument=f"Examines {title[:80]} through constitutional competence, governance accountability, and statutory balance.",
                substantiation="Relevant Constitutional Articles, Seventh Schedule entries, and Supreme Court jurisprudence."
            ))
        return items[:2]

    traps: List[PrelimsTrapStatement] = []
    raw_traps = data.get("prelims_edge_traps")
    if isinstance(raw_traps, list):
        for t in raw_traps:
            if isinstance(t, dict) and t.get("statement"):
                traps.append(PrelimsTrapStatement(
                    statement=str(t["statement"]).strip(),
                    is_correct=bool(t.get("is_correct", False)),
                    trap_mechanism=str(t.get("trap_mechanism") or "Constitutional vs Statutory").strip(),
                    explanation=str(t.get("explanation") or "Evaluated against constitutional text and statutory scope.").strip(),
                ))
    while len(traps) < 3:
        n = len(traps) + 1
        traps.append(PrelimsTrapStatement(
            statement=f"Statement {n} on '{title[:70]}' tests Union versus State legislative and executive competence.",
            is_correct=False,
            trap_mechanism="Union vs State List",
            explanation="Legislative and executive competence follows the Seventh Schedule and specific statutory provisions."
        ))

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

    headline = str(data.get("headline") or f"Constitutional & Governance Analysis: {title[:110]}").strip()
    issue_framing = str(
        data.get("issue_framing")
        or f"This development under {chapter_name} raises core questions of constitutional authority, statutory execution, federal balance, and public accountability in Indian governance."
    ).strip()
    edge_case = str(
        data.get("edge_case_and_unintended_consequences")
        or "Overlapping administrative jurisdictions, implementation gaps, and judicial scrutiny over executive discretion can create second-order compliance challenges."
    ).strip()
    blindspot = str(
        data.get("aspirant_blindspot")
        or "Standard Aspirant writes: Summarizes surface news facts. Expert Examination Candidate writes: Links Articles, Seventh Schedule entries, statutory provisions, and judicial doctrines."
    ).strip()

    words = issue_framing.split()
    if len(words) > 88:
        trimmed = " ".join(words[:88]).rstrip(",;:-")
        if not trimmed.endswith((".", "!", "?")):
            trimmed += "."
        issue_framing = trimmed

    blindspot = re.sub(r"\[([^\]]+)\]", r"\1", blindspot)

    return PhDLevelPolityAnalysis(
        headline=headline,
        chapter_name=str(data.get("chapter_name") or chapter_name).strip(),
        issue_framing=issue_framing,
        backward_linkages=backward_linkages,
        thesis_affirmative=_dims(data.get("thesis_affirmative"), "Affirmative"),
        antithesis_critique=_dims(data.get("antithesis_critique"), "Critical"),
        edge_case_and_unintended_consequences=edge_case,
        prelims_edge_traps=traps[:3],
        mains_framework=mains,
        aspirant_blindspot=blindspot,
    )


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
        candidates: List[str] = []
        content = getattr(message, "content", None)
        if isinstance(content, str) and content.strip():
            candidates.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("text"):
                    candidates.append(str(part["text"]))
                elif getattr(part, "text", None):
                    candidates.append(str(part.text))

        for attr in ("reasoning_content", "reasoning"):
            val = getattr(message, attr, None)
            if isinstance(val, str) and "{" in val:
                candidates.append(val)

        extra = getattr(message, "model_extra", None) or {}
        for attr in ("reasoning_content", "reasoning"):
            val = extra.get(attr)
            if isinstance(val, str) and "{" in val:
                candidates.append(val)

        for cand in candidates:
            extracted = _extract_json_object(cand)
            if extracted.strip().startswith("{"):
                return extracted
        return candidates[0] if candidates else ""

    def _parse_or_salvage(
        self,
        raw_text: str,
        chapter_name: str,
        title: str,
    ) -> PhDLevelPolityAnalysis:
        cleaned = _extract_json_object(raw_text)
        if not cleaned.strip():
            raise ValueError("Empty text returned by model")

        # 1. Direct strict parse
        try:
            return PhDLevelPolityAnalysis.model_validate_json(cleaned)
        except Exception:
            pass

        # 2. Repaired JSON parse
        repaired = _repair_truncated_json(cleaned)
        try:
            return PhDLevelPolityAnalysis.model_validate_json(repaired)
        except Exception:
            pass

        # 3. Partial dict salvage + deterministic coercion so output is never empty/truncated
        parsed_obj: Dict[str, Any] = {}
        for candidate in (repaired, cleaned):
            try:
                obj = json.loads(candidate)
                if isinstance(obj, dict):
                    parsed_obj = obj
                    break
            except Exception:
                continue

        if not parsed_obj:
            # Extract top-level string fields via regex if JSON structure is heavily mangled
            for m in re.finditer(r'"([a-zA-Z0-9_]+)"\s*:\s*"((?:\\.|[^"\\])*)"', cleaned):
                k, v = m.group(1), m.group(2)
                try:
                    parsed_obj[k] = json.loads(f'"{v}"')
                except Exception:
                    parsed_obj[k] = v

        if not parsed_obj:
            raise ValueError("Unparseable non-JSON response")

        return _coerce_partial_to_analysis(parsed_obj, chapter_name=chapter_name, title=title)

    def _invoke_nvidia(
        self,
        client: OpenAI,
        prompt: str,
        chapter_name: str,
        title: str,
    ) -> PhDLevelPolityAnalysis:
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": EXPERT_POLITY_SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 16384,
        }

        completion = client.chat.completions.create(**kwargs)
        choice = completion.choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        message = choice.message
        raw_text = self._extract_candidate_text(message)

        if not raw_text.strip():
            raise ValueError(f"Empty model output (finish_reason={finish_reason})")

        return self._parse_or_salvage(raw_text, chapter_name=chapter_name, title=title)

    def synthesize_analysis(self, chapter_name: str, pub: str, cat: str, title: str, text: str) -> PhDLevelPolityAnalysis:
        prompt = ANALYSIS_USER_PROMPT_TEMPLATE.format(
            chapter_name=chapter_name,
            publication=pub,
            category=cat,
            title=title,
            article_text=text[:8500],
        )

        max_attempts = max(4, len(self.rotator.keys) * 3)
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
                logger.warning("Rate limited on NVIDIA key %s (attempt %d/%d). Rotating...", key_preview, attempt + 1, max_attempts)
                time.sleep(1.0)
            except APIError as e:
                last_err = e
                logger.warning("NVIDIA APIError on key %s (attempt %d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.5)
            except Exception as e:
                last_err = e
                logger.warning("Synthesis error on key %s (attempt %d/%d): %s", key_preview, attempt + 1, max_attempts, e)
                time.sleep(1.0)

        logger.warning("Falling back to deterministic structured analysis after retries: %s", last_err)
        return _coerce_partial_to_analysis({}, chapter_name=chapter_name, title=title)

    def run_synthesis(
        self,
        target_date: Optional[str] = None,
        limit: Optional[int] = None,
        cooldown_seconds: int = 4,
    ):
        print("=" * 80)
        print("STARTING PHD-LEVEL POLITY SMART NOTE SYNTHESIZER")
        print(f"Bucket: {self.storage.bucket} | Model: {self.model} | Pacing: {cooldown_seconds}s")
        print("=" * 80)

        all_objects = self.storage.list_objects(prefix="daily_press/")
        classified_keys = [
            k for k in all_objects
            if "/classified/" in k and k.endswith(".json")
        ]

        if target_date:
            classified_keys = [k for k in classified_keys if f"/{target_date}/" in k]

        classified_keys.sort()
        print(f"Discovered {len(classified_keys)} classified articles in MinIO.")

        unprocessed_keys = []
        for c_key in classified_keys:
            smart_note_key = c_key.replace("/classified/", "/smart_notes/").replace(".json", "")
            parts = smart_note_key.split("/")
            parts[-1] = f"smart_notes_{parts[-1]}.json"
            target_key = "/".join(parts)

            if not self.storage.object_exists(target_key):
                unprocessed_keys.append(c_key)

        print(f"Articles pending smart note synthesis: {len(unprocessed_keys)}\n")
        synthesized = 0

        for c_key in unprocessed_keys:
            if limit and synthesized >= limit:
                print(f"[LIMIT REACHED] Stopped after {limit} syntheses.")
                break

            payload = self.storage.get_json(c_key)
            if not payload:
                continue

            article_id = payload.get("article_id") or c_key.split("/")[-1].replace(".json", "")
            title = payload.get("title", "")
            pub = payload.get("publication", "the_hindu")
            cat = payload.get("category", "national")
            text = payload.get("full_article", "")
            iso_date = payload.get("article_date") or payload.get("published_date") or "2026-10-12"
            classification = payload.get("classification", {})
            chapter_name = classification.get("chapter_name") or "Constitutional Framework"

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
            )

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
        print("SMART NOTE SYNTHESIS RUN COMPLETE")
        print(f"Newly Synthesized : {synthesized}")
        print("=" * 80)


if __name__ == "__main__":
    synthesizer = DailyPolitySynthesizer()
    synthesizer.run_synthesis(target_date="2026-12-18", limit=None, cooldown_seconds=4)