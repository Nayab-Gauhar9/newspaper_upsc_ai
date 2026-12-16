import os
import json
import re
import time
import sys
import itertools
from typing import Optional, List, Dict
import httpx
from dotenv import load_dotenv
from openai import OpenAI
from pydantic import BaseModel, Field, model_validator

from src.storage.minio_client import NewspaperStorage
from src.classifiers.taxonomy import LAXMIKANTH_8TH_EDITION, is_valid_chapter, get_chapter_title

load_dotenv()

TAXONOMY_STRING = "\n".join([f"{num}: {title}" for num, title in LAXMIKANTH_8TH_EDITION.items()])
DEFAULT_GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"


def strip_json_fences(raw_content: str) -> str:
    cleaned = (raw_content or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _parse_keys(raw_value: str) -> List[str]:
    if not raw_value:
        return []
    return [
        k.strip().strip("'").strip('"')
        for k in raw_value.replace("\n", ",").split(",")
        if k.strip()
    ]


class KeyRotator:
    """Round-robin OpenAI-compatible client rotator supporting Gemini and OpenRouter keys."""

    def __init__(self, provider: str = "gemini"):
        self.provider = (provider or "gemini").strip().lower()
        keys: List[str] = []
        default_headers: Optional[Dict[str, str]] = None

        if self.provider == "openrouter":
            for k in _parse_keys(os.getenv("OPENROUTER_API_KEYS", "")):
                if k not in keys:
                    keys.append(k)
            single_or = (os.getenv("OPENROUTER_API_KEY") or "").strip().strip("'").strip('"')
            if single_or and single_or not in keys:
                keys.append(single_or)
            idx = 1
            while True:
                numbered = (os.getenv(f"OPENROUTER_API_KEY_{idx}") or "").strip().strip("'").strip('"')
                if numbered and numbered not in keys:
                    keys.append(numbered)
                    idx += 1
                else:
                    break

            base_url = (os.getenv("OPENROUTER_BASE_URL") or "[https://openrouter.ai/api/v1](https://openrouter.ai/api/v1)").strip()
            default_headers = {
                "HTTP-Referer": os.getenv("OPENROUTER_SITE_URL", "[https://politymentor.com](https://politymentor.com)"),
                "X-Title": os.getenv("OPENROUTER_APP_NAME", "Polity Mentor"),
            }
        else:
            for k in _parse_keys(os.getenv("GEMINI_API_KEYS", "")):
                if k not in keys:
                    keys.append(k)
            for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                single = (os.getenv(env_name) or "").strip().strip("'").strip('"')
                if single and single not in keys:
                    keys.append(single)
            idx = 1
            while True:
                numbered = (os.getenv(f"GEMINI_API_KEY_{idx}") or "").strip().strip("'").strip('"')
                if numbered and numbered not in keys:
                    keys.append(numbered)
                    idx += 1
                else:
                    break

            base_url = (os.getenv("GEMINI_BASE_URL") or DEFAULT_GEMINI_BASE_URL).strip()

        if not keys:
            raise ValueError(
                f"No API keys found in .env for provider '{self.provider}'."
            )

        self.keys = keys
        self.base_url = base_url
        self._pool = itertools.cycle(keys)
        self._http_client = httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0))
        self.clients = {
            k: OpenAI(
                api_key=k,
                base_url=base_url,
                http_client=self._http_client,
                default_headers=default_headers,
            )
            for k in keys
        }
        print(f"[✓] KeyRotator ({self.provider}) initialized with {len(self.keys)} active key(s).")

    def get_next_client(self) -> tuple[str, OpenAI]:
        key = next(self._pool)
        return key, self.clients[key]


class ClassificationResult(BaseModel):
    is_relevant: Optional[bool] = Field(
        default=None,
        description="True if the article is relevant for Indian Polity (UPSC GS-II), False otherwise."
    )
    chapter_number: Optional[int] = Field(
        default=None,
        description="Exact Laxmikanth chapter number (1 to 92) if relevant, else null."
    )
    topic: Optional[str] = Field(
        default=None,
        description="Broad topic under the chapter (stored as metadata)."
    )
    subtopic: Optional[str] = Field(
        default=None,
        description="Specific concise subtopic (stored as metadata)."
    )
    reason: str = Field(
        default="",
        description="Concise reason for relevance or irrelevance (no more than 25 words)."
    )

    @model_validator(mode="after")
    def infer_relevance(self) -> "ClassificationResult":
        if self.is_relevant is None:
            self.is_relevant = bool(self.chapter_number is not None and self.chapter_number > 0)
        return self


SYSTEM_PROMPT = """You are a UPSC CSE Indian Polity and Governance (GS-II) evaluator.
You must output strictly valid JSON conforming to this schema:
{
  "is_relevant": true or false,
  "chapter_number": <int 1-92 or null>,
  "topic": <string or null>,
  "subtopic": <string or null>,
  "reason": <concise string under 25 words>
}"""

HUMAN_PROMPT_TEMPLATE = """Classify the following article for Indian Polity relevance.
Use exactly one Laxmikanth chapter when the article is relevant.
If it is not relevant, set is_relevant to false, and chapter_number, topic, and subtopic to null.
Keep the reason concise, no more than 25 words.
Return only the requested JSON object.

Laxmikanth chapters:
{chapters}

Article title:
{title}

Article text:
{article_text}"""


def sanitize_path(value: Optional[str]) -> str:
    if not value:
        return "General"
    val = str(value).strip().replace("/", "-").replace("\\", "-")
    val = re.sub(r'[:*?"<>|]', '', val)
    return val[:60].strip() or "General"


def countdown_sleep(seconds: int = 5):
    for remaining in range(seconds, 0, -1):
        sys.stdout.write(f"\r    [⏳ Pace Cooldown] {remaining:2d}s...")
        sys.stdout.flush()
        time.sleep(1)
    sys.stdout.write("\r" + " " * 80 + "\r")
    sys.stdout.flush()


def _is_rate_or_transient_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(
        token in msg
        for token in (
            "429",
            "rate limit",
            "rate_limit",
            "quota",
            "resource_exhausted",
            "too many requests",
            "502",
            "503",
            "504",
            "overloaded",
            "temporarily unavailable",
            "timeout",
            "connection",
        )
    )


class EditorialPIBClassifier:
    def __init__(self):
        self.rotator = KeyRotator(provider="gemini")
        self.model = (os.getenv("CLASSIFIER_MODEL") or "gemini-3.5-flash-lite").strip()
        self.storage = NewspaperStorage()

    def classify_article(self, title: str, text: str) -> ClassificationResult:
        truncated_text = text[:8000]
        prompt_content = HUMAN_PROMPT_TEMPLATE.format(
            chapters=TAXONOMY_STRING,
            title=title,
            article_text=truncated_text
        )

        attempts = 0
        max_attempts = len(self.rotator.keys)

        while attempts < max_attempts:
            key, client = self.rotator.get_next_client()
            key_preview = f"...{key[-6:]}"
            try:
                completion = client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt_content}
                    ],
                    response_format={"type": "json_object"},
                )
                raw_json = strip_json_fences(completion.choices[0].message.content)
                return ClassificationResult.model_validate_json(raw_json)
            except Exception as e:
                if _is_rate_or_transient_error(e):
                    attempts += 1
                    print(f"\n    [!] Transient/rate-limit error on key {key_preview}: {str(e)[:80]}. Rotating key...")
                    time.sleep(1)
                else:
                    print(f"\n    [!] Error on key {key_preview}: {e}")
                    raise e

        print("    [!] All Gemini keys hit rate/transient limits. Waiting 15s before final attempt...")
        time.sleep(15)
        _, client = self.rotator.get_next_client()
        completion = client.chat.completions.create(
            model=self.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt_content}
            ],
            response_format={"type": "json_object"},
        )
        raw_json = strip_json_fences(completion.choices[0].message.content)
        return ClassificationResult.model_validate_json(raw_json)

    def process_object(self, raw_key: str) -> bool:
        filename = raw_key.split("/")[-1]
        article_id = filename.replace(".json", "")

        classification_marker = f"newspaper/classifications/{article_id}.json"
        if self.storage.object_exists(classification_marker):
            return False

        payload = self.storage.get_json(raw_key)
        if not payload:
            return False

        article_id = payload.get("article_id", article_id)
        classification_marker = f"newspaper/classifications/{article_id}.json"
        if self.storage.object_exists(classification_marker):
            return False

        title = payload.get("title", "")
        pub = payload.get("publication", "")
        text = payload.get("full_article", "")

        if not text or len(text.split()) < 50:
            return False

        print(f"\n[+] Evaluating: {title[:55]}... ({pub})")
        res = self.classify_article(title, text)

        classification_data = res.model_dump()
        classification_data["article_id"] = article_id
        classification_data["publication"] = pub
        classification_data["title"] = title
        classification_data["source_key"] = raw_key

        self.storage.put_json(classification_marker, classification_data)

        if res.is_relevant and res.chapter_number and is_valid_chapter(res.chapter_number):
            chapter_name = get_chapter_title(res.chapter_number)
            chapter_dir = sanitize_path(chapter_name)

            dest_key = f"newspaper/classified/{chapter_dir}/{article_id}.json"

            stored_data = {
                **payload,
                "classification": {
                    **res.model_dump(),
                    "chapter_name": chapter_name
                }
            }
            self.storage.put_json(dest_key, stored_data)
            print(f"    [✓ POLITY SELECTED] -> {dest_key}")
            print(f"        Chapter {res.chapter_number}: {chapter_name}")
            print(f"        Topic: {res.topic} | Subtopic: {res.subtopic}")
            print(f"        Reason: {res.reason}")
        else:
            print(f"    [→ ARCHIVED] (Not Polity) -> {classification_marker}")
            print(f"        Reason: {res.reason}")

        return True


def run_classifier(limit: int = 15, cooldown_seconds: int = 5):
    classifier = EditorialPIBClassifier()
    storage = classifier.storage

    print("=" * 80)
    print("STARTING ROUND-ROBIN UPSC CLASSIFIER (FLAT CHAPTER SCHEMA)")
    print(f"Target Bucket: {storage.bucket} | Model: {classifier.model} | Pacing: {cooldown_seconds}s")
    print("=" * 80)

    all_newspaper_objects = storage.list_objects(prefix="newspaper/")
    raw_keys = [
        k for k in all_newspaper_objects
        if not k.startswith(("newspaper/classified/", "newspaper/classifications/"))
    ]

    unprocessed_keys = []
    for k in raw_keys:
        art_id = k.split("/")[-1].replace(".json", "")
        if not storage.object_exists(f"newspaper/classifications/{art_id}.json"):
            unprocessed_keys.append(k)

    print(f"Found {len(raw_keys)} total raw files. {len(unprocessed_keys)} remaining to classify.")

    processed = 0
    for key in unprocessed_keys:
        if processed >= limit:
            break

        did_run = classifier.process_object(key)
        if did_run:
            processed += 1
            if processed < limit:
                countdown_sleep(cooldown_seconds)

    print("\n" + "=" * 80)
    print(f"COMPLETED: Processed {processed} new articles.")
    print("=" * 80)


if __name__ == "__main__":
    run_classifier(limit=100, cooldown_seconds=15)