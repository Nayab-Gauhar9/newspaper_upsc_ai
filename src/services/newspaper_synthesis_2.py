import os
import re
import time
from typing import Any, Optional
from dotenv import load_dotenv
from openai import OpenAI

from src.storage.minio_client import NewspaperStorage
from src.classifiers.editorial_classifier import strip_json_fences
from src.classifiers.prompts import (
    PHD_UPSC_SYSTEM_PROMPT,
    TOPIC_EVOLUTION_USER_PROMPT,
    UPSCPhDIntelligence,
)

load_dotenv()

NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
SINGLE_MODEL = "nvidia/nemotron-3.5-super-vl-120b-a12b"
MAX_RETRIES_PER_ARTICLE = 3
MAX_OUTPUT_TOKENS = 12288


def _get_field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _set_field(obj: Any, key: str, value: Any) -> None:
    if obj is None:
        return
    if isinstance(obj, dict):
        obj[key] = value
    else:
        setattr(obj, key, value)


def _coerce_bool(val: Any, default: bool = True) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("true", "yes", "1", "correct"):
            return True
        if norm in ("false", "no", "0", "incorrect"):
            return False
    return default


def _is_non_empty_str(val: Any) -> bool:
    return isinstance(val, str) and len(val.strip()) > 0


def _build_prelims_statement(
    existing_stmts: Any,
    statement: str,
    is_correct: bool,
    explanation: str,
) -> Any:
    payload = {
        "statement": statement,
        "is_correct": bool(is_correct),
        "explanation": explanation,
    }
    if isinstance(existing_stmts, list) and existing_stmts:
        sample = existing_stmts[0]
        if not isinstance(sample, dict) and hasattr(type(sample), "model_validate"):
            try:
                return type(sample).model_validate(payload)
            except Exception:
                pass

    try:
        from src.classifiers import prompts as prompts_mod

        stmt_cls = getattr(prompts_mod, "PrelimsStatement", None)
        if stmt_cls is not None and hasattr(stmt_cls, "model_validate"):
            return stmt_cls.model_validate(payload)
    except Exception:
        pass

    return payload


def _build_dialectic_item(
    existing_items: Any,
    argument: str,
    substantiation: str,
) -> Any:
    payload = {
        "argument": argument,
        "substantiation": substantiation,
    }
    if isinstance(existing_items, list) and existing_items:
        sample = existing_items[0]
        if not isinstance(sample, dict) and hasattr(type(sample), "model_validate"):
            try:
                return type(sample).model_validate(payload)
            except Exception:
                pass
    return payload


def _extract_articles_from_text(combined_text: str) -> list[str]:
    matches = re.findall(r"\bArticle\s+\d+[A-Z]?(?:\s*\(\d+\))?\b", combined_text)
    seen: list[str] = []
    for m in matches:
        cleaned = re.sub(r"\s+", " ", m).strip()
        if cleaned not in seen:
            seen.append(cleaned)
    return seen[:6]


def _extract_acts_from_text(combined_text: str) -> list[str]:
    patterns = [
        r"\b[A-Z][A-Za-z\s\(\)\-]+(?:Act|Rules|Code|Regulation),\s*\d{4}\b",
        r"\bFundamental Rules\s*\(FR\)\s*\d+\b",
        r"\bFR\s*\d+\b",
    ]
    seen: list[str] = []
    for pat in patterns:
        for m in re.findall(pat, combined_text):
            cleaned = re.sub(r"\s+", " ", m).strip()
            if len(cleaned) > 4 and cleaned not in seen:
                seen.append(cleaned)
    return seen[:5]


def _extract_committees_from_text(combined_text: str) -> list[str]:
    patterns = [
        r"\b(?:Second|2nd|First|1st)?\s*Administrative Reforms Commission(?:\s*\(\d{4}\))?\b",
        r"\b2nd ARC\b",
        r"\b[A-Z][A-Za-z\s]+(?:Committee|Commission)(?:\s*\(\d{4}\))?\b",
    ]
    seen: list[str] = []
    for pat in patterns:
        for m in re.findall(pat, combined_text):
            cleaned = re.sub(r"\s+", " ", m).strip()
            if len(cleaned) > 5 and cleaned not in seen:
                seen.append(cleaned)
    return seen[:5]


def _needs_llm_polish(intel: UPSCPhDIntelligence) -> bool:
    mf = _get_field(intel, "mains_model_framework") or {}
    pef = _get_field(intel, "prelims_event_facts") or {}
    pfs = _get_field(intel, "prelims_factsheet") or {}

    if not _is_non_empty_str(_get_field(mf, "body_dimensions", "")):
        return True
    if not _is_non_empty_str(_get_field(mf, "way_forward_reforms", "")):
        return True

    stmts = _get_field(pef, "prelims_statements") or []
    if not isinstance(stmts, list) or len(stmts) < 2:
        return True

    if not _get_field(pfs, "statutory_acts_sections") and not _get_field(pfs, "key_reform_committees"):
        return True

    return False


def _ensure_dialectic_complete(
    dialectic: Any,
    chapter: str,
    topic: str,
    title: str,
    fallback_refs: list[str],
) -> Any:
    ref_text = ", ".join(fallback_refs) if fallback_refs else f"{chapter} — {topic}"
    if dialectic is None:
        dialectic = {}

    for side_key, default_arg in (
        (
            "thesis_affirmative_dimension",
            f"Measures and institutional actions around '{title}' support governance and policy objectives in {topic}.",
        ),
        (
            "antithesis_critique_dimension",
            f"Implementation, oversight, and accountability challenges require careful scrutiny in {topic} under {chapter}.",
        ),
    ):
        items = _get_field(dialectic, side_key)
        if not isinstance(items, list) or not items:
            items = [_build_dialectic_item(items, default_arg, ref_text)]
        else:
            for item in items:
                if item is None:
                    continue
                arg = _get_field(item, "argument", "")
                if not _is_non_empty_str(arg):
                    _set_field(item, "argument", default_arg)
                sub = _get_field(item, "substantiation", "")
                if not _is_non_empty_str(sub):
                    _set_field(item, "substantiation", ref_text)
        _set_field(dialectic, side_key, items)

    return dialectic


class NvidiaSynthesisPipeline:
    """1-Week Standalone Test Pipeline using a single NVIDIA NIM model
    (`nvidia/nemotron-3.5-super-vl-120b-a12b`) with up to 3 retries per article
    and automatic skip on failure. Does not modify newspaper_synthesis.py.
    """

    def __init__(self):
        self.storage = NewspaperStorage()
        raw_keys = os.getenv("NVIDIA_API_KEYS") or os.getenv("NVIDIA_API_KEY") or ""
        self.keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        if not self.keys:
            raise RuntimeError("Missing NVIDIA_API_KEY (or NVIDIA_API_KEYS) in .env")

        self.key_index = 0
        self.model = SINGLE_MODEL

    def _get_next_client(self) -> tuple[str, OpenAI]:
        key = self.keys[self.key_index % len(self.keys)]
        self.key_index += 1
        client = OpenAI(base_url=NVIDIA_BASE_URL, api_key=key, timeout=90.0)
        return key, client

    def _call_model(self, client: OpenAI, system_prompt: str, user_prompt: str, schema: Optional[dict[str, Any]] = None):
        if schema is not None:
            try:
                return client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=0.2,
                    max_tokens=MAX_OUTPUT_TOKENS,
                    response_format={
                        "type": "json_schema",
                        "json_schema": {
                            "name": "upsc_phd_intelligence",
                            "strict": False,
                            "schema": schema,
                        },
                    },
                    extra_body={"reasoning_effort": "none"},
                )
            except Exception:
                pass

        return client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
            max_tokens=MAX_OUTPUT_TOKENS,
            response_format={"type": "json_object"},
            extra_body={"reasoning_effort": "none"},
        )

    def _polish_incomplete_sections(
        self,
        client: OpenAI,
        intel: UPSCPhDIntelligence,
        chapter: str,
        topic: str,
        title: str,
        text: str,
    ) -> UPSCPhDIntelligence:
        """Single-pass targeted completion if mains_model_framework, prelims_statements,
        or prelims_factsheet lists came back sparse.
        """
        if not _needs_llm_polish(intel):
            return intel

        current_json = intel.model_dump_json() if hasattr(intel, "model_dump_json") else "{}"
        polish_prompt = (
            f"Review this UPSCPhDIntelligence JSON for Chapter '{chapter}', Topic '{topic}', Title '{title}'.\n"
            "Complete any empty or sparse fields in mains_model_framework (introduction_hook, body_dimensions, "
            "way_forward_reforms), prelims_event_facts (including at least 2 concrete true/false prelims_statements "
            "with explanation), and prelims_factsheet (constitutional_articles, statutory_acts_sections, "
            "nodal_body, body_character, tenure_and_removal, key_reform_committees) using accurate Indian Polity "
            "and the source text. Keep existing strong sections intact and return ONLY valid JSON.\n\n"
            f"CURRENT JSON:\n{current_json[:6000]}\n\n"
            f"SOURCE EXCERPT:\n{text[:3500]}"
        )
        try:
            resp = self._call_model(client, PHD_UPSC_SYSTEM_PROMPT, polish_prompt, schema=None)
            choice = resp.choices[0] if resp.choices else None
            raw_content = (getattr(choice.message, "content", "") if choice and choice.message else "") or ""
            if raw_content.strip():
                polished = UPSCPhDIntelligence.model_validate_json(strip_json_fences(raw_content))
                return polished
        except Exception:
            pass
        return intel

    def _ensure_complete_intelligence(
        self,
        intel: UPSCPhDIntelligence,
        chapter: str,
        topic: str,
        title: str,
        source_text: str,
    ) -> UPSCPhDIntelligence:
        headline = _get_field(intel, "headline", "")
        if not _is_non_empty_str(headline):
            _set_field(intel, "headline", title or f"{chapter}: {topic}")

        slug = _get_field(intel, "issue_slug", "")
        if not _is_non_empty_str(slug):
            base = re.sub(r"[^a-z0-9]+", "-", f"{chapter}-{topic}-{title}".lower()).strip("-")
            _set_field(intel, "issue_slug", base[:80] or "polity-current-affairs")

        status = _get_field(intel, "suggested_status", "")
        if not _is_non_empty_str(status):
            _set_field(intel, "suggested_status", "active")

        dialectic = _get_field(intel, "dialectical_matrix")
        dialectic_str = str(dialectic) if dialectic else ""

        context_blob = " ".join(
            [
                title or "",
                str(_get_field(intel, "headline", "") or ""),
                str(_get_field(intel, "theoretical_and_constitutional_context", "") or ""),
                str(_get_field(intel, "executive_synthesis", "") or ""),
                dialectic_str,
                (source_text or "")[:3000],
            ]
        )
        extracted_articles = _extract_articles_from_text(context_blob)
        extracted_acts = _extract_acts_from_text(context_blob)
        extracted_committees = _extract_committees_from_text(context_blob)

        raw_anchors = _get_field(intel, "constitutional_anchors", []) or []
        anchors = [
            a.strip()
            for a in raw_anchors
            if isinstance(a, str) and a.strip() and f"{chapter} ({topic})" not in a
        ]
        if not anchors:
            anchors = extracted_articles or [f"{chapter} — {topic}"]
        _set_field(intel, "constitutional_anchors", anchors)

        dialectic = _ensure_dialectic_complete(
            dialectic,
            chapter=chapter,
            topic=topic,
            title=title,
            fallback_refs=extracted_articles + extracted_acts + anchors[:2],
        )
        _set_field(intel, "dialectical_matrix", dialectic)

        mf = _get_field(intel, "mains_model_framework")
        if mf is None:
            mf = {}
            _set_field(intel, "mains_model_framework", mf)

        intro = _get_field(mf, "introduction_hook", "")
        if not _is_non_empty_str(intro):
            _set_field(
                mf,
                "introduction_hook",
                f"'{title}' underscores key governance and institutional dynamics in {topic} "
                f"({chapter}), offering structured relevance for UPSC GS-II.",
            )

        body = _get_field(mf, "body_dimensions", "")
        if not _is_non_empty_str(body):
            _set_field(
                mf,
                "body_dimensions",
                f"Examine constitutional and statutory provisions ({', '.join(anchors)}), "
                f"institutional roles and checks, and implementation challenges under {topic}.",
            )

        way_fwd = _get_field(mf, "way_forward_reforms", "")
        if not _is_non_empty_str(way_fwd):
            _set_field(
                mf,
                "way_forward_reforms",
                "Ensure clear statutory mandate, institutional accountability, transparent "
                "execution mechanisms, and periodic review aligned with constitutional norms.",
            )

        pef = _get_field(intel, "prelims_event_facts")
        if pef is None:
            pef = {}
            _set_field(intel, "prelims_event_facts", pef)

        provisions = _get_field(pef, "provisions_invoked")
        if not isinstance(provisions, list) or not provisions:
            _set_field(pef, "provisions_invoked", extracted_articles or anchors[:3])

        nodal_auth = _get_field(pef, "nodal_authority", "")
        if not _is_non_empty_str(nodal_auth) or "Concerned Ministry" in nodal_auth:
            nodal_auth = f"{topic} / Relevant Ministry ({chapter})"
            _set_field(pef, "nodal_authority", nodal_auth)

        legal_status = _get_field(pef, "legal_status", "")
        if not _is_non_empty_str(legal_status) or legal_status.strip().lower() == "constitutional body":
            legal_status = "Executive / Statutory"
            _set_field(pef, "legal_status", legal_status)

        thresholds = _get_field(pef, "critical_thresholds", "")
        if not _is_non_empty_str(thresholds):
            _set_field(
                pef,
                "critical_thresholds",
                "Governed by applicable statutory rules, notifications, or constitutional provisions.",
            )

        stmts = _get_field(pef, "prelims_statements")
        if not isinstance(stmts, list):
            stmts = []

        normalized_stmts = []
        for s in stmts:
            s_text = _get_field(s, "statement", "")
            s_exp = _get_field(s, "explanation", "")
            s_corr = _coerce_bool(_get_field(s, "is_correct", True), default=True)
            if _is_non_empty_str(s_text):
                normalized_stmts.append(
                    _build_prelims_statement(
                        stmts,
                        statement=s_text.strip(),
                        is_correct=s_corr,
                        explanation=(s_exp or "").strip()
                        or f"Evaluated against standard Indian Polity and {chapter}.",
                    )
                )

        if len(normalized_stmts) < 1:
            normalized_stmts.append(
                _build_prelims_statement(
                    normalized_stmts,
                    statement=f"The news item '{title}' relates to {topic} within the {chapter} domain.",
                    is_correct=True,
                    explanation=f"Verified from the reported event under {chapter} / {topic}.",
                )
            )
        if len(normalized_stmts) < 2:
            ref_anchor = anchors[0] if anchors else f"{chapter} framework"
            normalized_stmts.append(
                _build_prelims_statement(
                    normalized_stmts,
                    statement=(
                        f"Every executive or administrative action under {topic} is automatically "
                        f"exempt from judicial review and legislative oversight."
                    ),
                    is_correct=False,
                    explanation=(
                        f"Executive actions under {ref_anchor} remain subject to constitutional "
                        f"limits, statutory rules, and judicial/legislative accountability."
                    ),
                )
            )
        _set_field(pef, "prelims_statements", normalized_stmts)

        pfs = _get_field(intel, "prelims_factsheet")
        if pfs is None:
            pfs = {}
            _set_field(intel, "prelims_factsheet", pfs)

        pfs_articles = _get_field(pfs, "constitutional_articles")
        if not isinstance(pfs_articles, list) or not pfs_articles:
            _set_field(pfs, "constitutional_articles", extracted_articles or anchors)

        pfs_acts = _get_field(pfs, "statutory_acts_sections")
        if not isinstance(pfs_acts, list) or not pfs_acts:
            _set_field(pfs, "statutory_acts_sections", extracted_acts)

        pfs_nodal = _get_field(pfs, "nodal_body", "")
        if not _is_non_empty_str(pfs_nodal) or "Concerned Ministry" in pfs_nodal:
            _set_field(pfs, "nodal_body", nodal_auth)

        pfs_char = _get_field(pfs, "body_character", "")
        if not _is_non_empty_str(pfs_char) or pfs_char.strip().lower() == "constitutional body":
            _set_field(pfs, "body_character", legal_status)

        pfs_tenure = _get_field(pfs, "tenure_and_removal", "")
        if not _is_non_empty_str(pfs_tenure):
            _set_field(
                pfs,
                "tenure_and_removal",
                "Subject to relevant constitutional articles, service rules, or enabling statute.",
            )

        pfs_committees = _get_field(pfs, "key_reform_committees")
        if not isinstance(pfs_committees, list) or not pfs_committees:
            _set_field(pfs, "key_reform_committees", extracted_committees)

        return intel

    def synthesize_intelligence(
        self,
        chapter: str,
        topic: str,
        pub: str,
        title: str,
        text: str,
    ) -> UPSCPhDIntelligence:
        strict_addon = (
            "\n\nMANDATORY OUTPUT COMPLETENESS:\n"
            "1. Do NOT stop early or leave any sub-object or string sparse. You MUST generate rich, "
            "article-specific content for:\n"
            "   - dialectical_matrix: EVERY thesis and antithesis item MUST have a non-empty 'substantiation' "
            "citing constitutional articles, statutes, committees, or case law.\n"
            "   - mains_model_framework: ALL 3 keys (introduction_hook, body_dimensions, way_forward_reforms) "
            "as detailed GS-II guidance.\n"
            "   - prelims_event_facts: provisions_invoked, nodal_authority, legal_status, critical_thresholds, "
            "AND at least 2 prelims_statements (each with statement, is_correct boolean, and explanation).\n"
            "   - prelims_factsheet: constitutional_articles, statutory_acts_sections, nodal_body, "
            "body_character, tenure_and_removal, and key_reform_committees.\n"
            "2. Distinguish accurately between Constitutional bodies, Statutory bodies, and Executive/Civil Service roles."
        )
        prompt = (
            TOPIC_EVOLUTION_USER_PROMPT.format(
                chapter_name=chapter,
                topic=topic,
                publication=pub,
                title=title,
                existing_candidates="None (Standalone synthesis pass)",
                text=text[:8500],
            )
            + strict_addon
        )

        schema = UPSCPhDIntelligence.model_json_schema()
        last_error: Optional[Exception] = None
        backoff_schedule = [2.0, 6.0, 15.0]

        for attempt in range(1, MAX_RETRIES_PER_ARTICLE + 1):
            key, client = self._get_next_client()
            key_preview = f"...{key[-6:]}"
            try:
                resp = self._call_model(client, PHD_UPSC_SYSTEM_PROMPT, prompt, schema=schema)
                choice = resp.choices[0] if resp.choices else None
                finish_reason = getattr(choice, "finish_reason", None) if choice else None
                raw_content = (getattr(choice.message, "content", "") if choice and choice.message else "") or ""

                if not raw_content.strip():
                    raise ValueError(f"Empty content (finish_reason={finish_reason})")

                raw_json = strip_json_fences(raw_content)
                try:
                    parsed = UPSCPhDIntelligence.model_validate_json(raw_json)
                except Exception as parse_err:
                    if finish_reason == "length":
                        raise ValueError(f"Output truncated at max_tokens: {parse_err}") from parse_err
                    raise

                parsed = self._polish_incomplete_sections(
                    client=client,
                    intel=parsed,
                    chapter=chapter,
                    topic=topic,
                    title=title,
                    text=text,
                )
                return self._ensure_complete_intelligence(parsed, chapter, topic, title, text)

            except Exception as e:
                last_error = e
                err_str = str(e)
                wait_s = backoff_schedule[min(attempt - 1, len(backoff_schedule) - 1)]
                if "429" in err_str or "rate" in err_str.lower():
                    wait_s = max(wait_s, 12.0)
                print(
                    f"    [!] Attempt {attempt}/{MAX_RETRIES_PER_ARTICLE} on key {key_preview} "
                    f"failed: {err_str[:95]}. Waiting {wait_s:.0f}s..."
                )
                if attempt < MAX_RETRIES_PER_ARTICLE:
                    time.sleep(wait_s)

        raise RuntimeError(
            f"Failed after {MAX_RETRIES_PER_ARTICLE} attempts on {self.model}: {last_error}"
        )

    def process_all_classified(
        self,
        limit: Optional[int] = None,
        delay_between_calls: float = 2.0,
    ):
        objects = [
            k
            for k in self.storage.list_objects(prefix="newspaper/classified/")
            if k.endswith(".json") and "smart_notes_" not in k
        ]
        print(
            f"\n[NVIDIA SINGLE-MODEL TEST] Model: {self.model} | "
            f"Max Retries: {MAX_RETRIES_PER_ARTICLE} | Found {len(objects)} articles."
        )

        processed = 0
        synthesized = 0
        skipped = 0
        failed_skipped = 0

        try:
            for object_name in objects:
                if limit is not None and synthesized >= limit:
                    print(f"\n[LIMIT REACHED] Stopped after {limit} articles.")
                    break

                processed += 1
                if processed % 250 == 0:
                    print(
                        f"  [PROGRESS] Scanned {processed}/{len(objects)} | "
                        f"Synthesized: {synthesized} | Skipped Existing: {skipped} | Failed: {failed_skipped}"
                    )

                parts = object_name.split("/")
                if len(parts) < 4:
                    continue

                chapter_name = parts[2]
                article_id = parts[3].replace(".json", "")
                notes_object_name = f"newspaper/smart_notes/{chapter_name}/smart_notes_{article_id}.json"

                try:
                    if self.storage.object_exists(notes_object_name):
                        skipped += 1
                        continue

                    payload = self.storage.get_json(object_name)
                    if not payload:
                        continue

                    pub = payload.get("publication", "editorial")
                    title = payload.get("title", "")
                    text = payload.get("full_article", "")
                    topic = payload.get("classification", {}).get("topic") or chapter_name

                    if not text or len(text.split()) < 60:
                        continue

                    print(f"\n{'='*75}")
                    print(f"[NVIDIA SYNTHESIS] ID: {article_id} | Source: {pub.upper()}")
                    print(f"Chapter: {chapter_name} | Topic: {topic}")
                    print(f"Title: {title[:55]}...")
                    print(f"{'='*75}")

                    intel = self.synthesize_intelligence(
                        chapter=chapter_name,
                        topic=topic,
                        pub=pub,
                        title=title,
                        text=text,
                    )
                    intel_dict = intel.model_dump(mode="json")
                    intel_dict["source_article_id"] = article_id
                    intel_dict["publication"] = pub
                    self.storage.put_json(notes_object_name, intel_dict)
                    synthesized += 1
                    print(f" -> [MINIO SUCCESS] Uploaded to: '{notes_object_name}'")

                    if synthesized < (limit or float("inf")):
                        time.sleep(delay_between_calls)

                except Exception as e:
                    failed_skipped += 1
                    print(f"[SKIPPED AFTER {MAX_RETRIES_PER_ARTICLE} RETRIES] {article_id}: {e}")
                    continue

        except KeyboardInterrupt:
            print("\n[INTERRUPTED] Received Ctrl+C. Printing summary before exit...")

        print(f"\n{'='*75}")
        print("NVIDIA SINGLE-MODEL SYNTHESIS SUMMARY")
        print(f"Total Scanned     : {processed}")
        print(f"Already Existing  : {skipped}")
        print(f"Synthesized       : {synthesized}")
        print(f"Skipped on Error  : {failed_skipped}")
        print(f"{'='*75}")


if __name__ == "__main__":
    pipeline = NvidiaSynthesisPipeline()
    pipeline.process_all_classified(limit=None, delay_between_calls=2.0)