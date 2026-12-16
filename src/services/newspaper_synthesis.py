import os
import time
from typing import Optional
from dotenv import load_dotenv

from src.storage.minio_client import NewspaperStorage
from src.classifiers.editorial_classifier import KeyRotator, strip_json_fences
from src.classifiers.prompts import (
    PHD_UPSC_SYSTEM_PROMPT,
    TOPIC_EVOLUTION_USER_PROMPT,
    UPSCPhDIntelligence,
)

load_dotenv()


class NewspaperSynthesisPipeline:
    """Stage 1: Dedicated synthesis pipeline.
    Reads classified articles from MinIO, invokes the LLM, and persists
    synthesized smart notes back to MinIO (newspaper/smart_notes/...).
    """

    def __init__(self):
        self.storage = NewspaperStorage()
        self.rotator = KeyRotator(provider="gemini")
        self.model = (os.getenv("SYNTHESIS_MODEL") or "gemini-3.5-flash-lite").strip()

    def synthesize_intelligence(
        self,
        chapter: str,
        topic: str,
        pub: str,
        title: str,
        text: str,
    ) -> UPSCPhDIntelligence:
        # Prompt formatted without demanding live DB slugs in Stage 1
        prompt = TOPIC_EVOLUTION_USER_PROMPT.format(
            chapter_name=chapter,
            topic=topic,
            publication=pub,
            title=title,
            existing_candidates="None (Standalone synthesis pass)",
            text=text[:8500],
        )

        attempts = 0
        max_attempts = len(self.rotator.keys)
        last_error: Optional[Exception] = None

        while attempts < max_attempts:
            key, client = self.rotator.get_next_client()
            key_preview = f"...{key[-6:]}"
            try:
                resp = client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {"role": "system", "content": PHD_UPSC_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    response_format={"type": "json_object"},
                )
                raw_json = strip_json_fences(resp.choices[0].message.content)
                return UPSCPhDIntelligence.model_validate_json(raw_json)
            except Exception as e:
                last_error = e
                attempts += 1
                print(
                    f"    [!] Gemini synthesis error on key {key_preview}: {str(e)[:90]}. Retrying next key..."
                )
                time.sleep(1)

        raise RuntimeError(f"All Gemini API keys exhausted during synthesis: {last_error}")

    def process_all_classified(
        self,
        limit: Optional[int] = None,
        delay_between_calls: float = 5.0,
    ):
        objects = [
            k
            for k in self.storage.list_objects(prefix="newspaper/classified/")
            if k.endswith(".json") and "smart_notes_" not in k
        ]
        print(f"\n[SYNTHESIS STAGE] Found {len(objects)} classified articles in MinIO.")

        processed = 0
        synthesized = 0
        skipped = 0

        for object_name in objects:
            if limit is not None and synthesized >= limit:
                print(f"\n[LIMIT REACHED] Stopped after {limit} articles.")
                break

            processed += 1
            parts = object_name.split("/")
            if len(parts) < 4:
                continue

            chapter_name = parts[2]
            filename = parts[3]
            article_id = filename.replace(".json", "")

            notes_object_name = (
                f"newspaper/smart_notes/{chapter_name}/smart_notes_{article_id}.json"
            )

            if self.storage.object_exists(notes_object_name):
                skipped += 1
                continue

            payload = self.storage.get_json(object_name)
            if not payload:
                continue

            pub = payload.get("publication", "editorial")
            title = payload.get("title", "")
            text = payload.get("full_article", "")
            classification = payload.get("classification", {})
            topic = classification.get("topic") or chapter_name

            if not text or len(text.split()) < 60:
                continue

            print(f"\n{'='*75}")
            print(f"[SYNTHESIS START] ID: {article_id} | Source: {pub.upper()}")
            print(f"Chapter: {chapter_name} | Topic: {topic}")
            print(f"Title: {title[:55]}...")
            print(f"{'='*75}")

            try:
                # 1. Synthesize via Gemini
                intel = self.synthesize_intelligence(
                    chapter=chapter_name,
                    topic=topic,
                    pub=pub,
                    title=title,
                    text=text,
                )

                # 2. Persist directly to MinIO
                intel_dict = intel.model_dump()
                intel_dict["source_article_id"] = article_id
                intel_dict["publication"] = pub
                self.storage.put_json(notes_object_name, intel_dict)
                synthesized += 1
                print(f" -> [MINIO SUCCESS] Uploaded to: '{notes_object_name}'")

                if synthesized < (limit or float("inf")):
                    time.sleep(delay_between_calls)

            except Exception as e:
                print(f"[ERROR] Failed synthesizing {article_id}: {e}")

        print(f"\n{'='*75}")
        print("STAGE 1 SYNTHESIS SUMMARY")
        print(f"Total Scanned : {processed}")
        print(f"Skipped       : {skipped}")
        print(f"Synthesized   : {synthesized}")
        print(f"{'='*75}")


if __name__ == "__main__":
    pipeline = NewspaperSynthesisPipeline()
    pipeline.process_all_classified(limit=None, delay_between_calls=5)