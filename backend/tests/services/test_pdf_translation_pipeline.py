import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import fitz

from app.database import (
    complete_translation_job,
    create_job,
    run_migrations,
    update_job_status,
)
from app.services.block_translation import BlockTranslationResult
from app.services.llm_client import LLMConfig
from app.services.pdf_translation_pipeline import run_pdf_translation_pipeline
from app.services.pdf_validator import ArtifactValidationResult


class PdfPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_fallback_validation_retries_until_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "form.pdf"
            doc = fitz.open()
            doc.new_page()
            doc.save(source)
            doc.close()
            invalid = ArtifactValidationResult(
                False, "page_translation_missing", "page 1 untranslated", (), {}
            )
            valid = ArtifactValidationResult(True, None, "ok", (), {})
            translate_mock = AsyncMock(
                return_value=BlockTranslationResult({0: "缺陷已纠正"}, [], 20)
            )
            progress = []
            with (
                patch(
                    "app.services.pdf_translation_pipeline.translate_pdf_with_pdfmath",
                    return_value=(root / "bad.pdf", root / "bad-dual.pdf"),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.validate_translated_pdf",
                    side_effect=[invalid, invalid, valid],
                ),
                patch(
                    "app.services.pdf_translation_pipeline.translate_units",
                    new=translate_mock,
                ),
                patch(
                    "app.services.pdf_translation_pipeline.build_translated_pdf"
                ),
            ):
                result = await run_pdf_translation_pipeline(
                    source,
                    root,
                    [],
                    [],
                    [],
                    {},
                    [],
                    LLMConfig("glm", "key", "url", "model"),
                    "English",
                    "Simplified Chinese",
                    ["original"],
                    "china-s",
                    lambda *args: progress.append(args),
                )
            self.assertTrue(result.validation.valid)
            self.assertEqual(translate_mock.await_count, 2)
            self.assertTrue(
                any("retrying" in event[3].casefold() for event in progress)
            )

    async def test_primary_engine_error_triggers_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "form.pdf"
            doc = fitz.open()
            doc.new_page()
            doc.save(source)
            doc.close()
            valid = ArtifactValidationResult(True, None, "ok", (), {})
            progress = []
            with (
                patch(
                    "app.services.pdf_translation_pipeline.translate_pdf_with_pdfmath",
                    side_effect=RuntimeError("engine crashed"),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.validate_translated_pdf",
                    return_value=valid,
                ),
                patch(
                    "app.services.pdf_translation_pipeline.translate_units",
                    new=AsyncMock(
                        return_value=BlockTranslationResult(
                            {0: "缺陷已纠正"}, [], 20
                        )
                    ),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.build_translated_pdf"
                ),
            ):
                result = await run_pdf_translation_pipeline(
                    source,
                    root,
                    [],
                    [],
                    [],
                    {},
                    [],
                    LLMConfig("glm", "key", "url", "model"),
                    "English",
                    "Simplified Chinese",
                    ["original"],
                    "china-s",
                    lambda *args: progress.append(args),
                )
            self.assertTrue(result.fallback_used)
            self.assertTrue(
                any("engine crashed" in event[3] for event in progress)
            )

    async def test_invalid_primary_artifact_triggers_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "form.pdf"
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((72, 72), "Deficiency rectified")
            doc.save(source)
            doc.close()
            invalid = ArtifactValidationResult(
                False, "target_language_missing", "no Chinese", (), {}
            )
            valid = ArtifactValidationResult(True, None, "ok", (), {})
            progress = []
            block_result = BlockTranslationResult({0: "缺陷已纠正"}, [], 20)
            with (
                patch(
                    "app.services.pdf_translation_pipeline.translate_pdf_with_pdfmath",
                    return_value=(root / "bad.pdf", root / "bad-dual.pdf"),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.validate_translated_pdf",
                    side_effect=[invalid, valid],
                ),
                patch(
                    "app.services.pdf_translation_pipeline.validate_bilingual_pdf",
                    return_value=valid,
                ),
                patch(
                    "app.services.pdf_translation_pipeline.translate_units",
                    new=AsyncMock(return_value=block_result),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.build_translated_pdf"
                ),
                patch("app.services.pdf_translation_pipeline.build_bilingual_pdf"),
            ):
                result = await run_pdf_translation_pipeline(
                    source,
                    root,
                    [],
                    [],
                    [],
                    {},
                    [],
                    LLMConfig("glm", "key", "url", "model"),
                    "English",
                    "Simplified Chinese",
                    ["original", "bilingual"],
                    "china-s",
                    lambda *args: progress.append(args),
                )
            self.assertTrue(result.fallback_used)
            self.assertTrue(result.validation.valid)
            self.assertTrue(
                any(event[0] == "fallback_translation" for event in progress)
            )

    async def test_invalid_fallback_artifact_is_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "form.pdf"
            doc = fitz.open()
            doc.new_page()
            doc.save(source)
            doc.close()
            invalid = ArtifactValidationResult(
                False, "target_language_missing", "no Chinese", (), {}
            )
            with (
                patch(
                    "app.services.pdf_translation_pipeline.translate_pdf_with_pdfmath",
                    return_value=(root / "bad.pdf", root / "bad-dual.pdf"),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.validate_translated_pdf",
                    side_effect=[invalid, invalid, invalid, invalid],
                ),
                patch(
                    "app.services.pdf_translation_pipeline.translate_units",
                    new=AsyncMock(
                        return_value=BlockTranslationResult(
                            {0: "缺陷已纠正"}, [], 20
                        )
                    ),
                ),
                patch(
                    "app.services.pdf_translation_pipeline.build_translated_pdf"
                ),
            ):
                with self.assertRaisesRegex(
                    RuntimeError, "after 3 fallback attempts"
                ):
                    await run_pdf_translation_pipeline(
                        source,
                        root,
                        [],
                        [],
                        [],
                        {},
                        [],
                        LLMConfig("glm", "key", "url", "model"),
                        "English",
                        "Simplified Chinese",
                        ["original"],
                        "china-s",
                        lambda *args: None,
                    )


class PdfCompletionGuardTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        run_migrations(self.conn)
        self.job_id = create_job(
            self.conn,
            "form.pdf",
            "pdf",
            100,
            "en",
            "zh",
            "[]",
            '["original"]',
        )

    def tearDown(self):
        self.conn.close()

    def test_pdf_cannot_complete_through_legacy_status_update(self):
        with self.assertRaisesRegex(ValueError, "complete_translation_job"):
            update_job_status(self.conn, self.job_id, "completed", progress=1.0)

    def test_atomic_completion_rejects_failed_validation(self):
        with self.assertRaisesRegex(ValueError, "passing validation"):
            complete_translation_job(
                self.conn,
                self.job_id,
                original_path="translated.pdf",
                bilingual_path=None,
                parsed_text="[]",
                term_map_used="[]",
                terms_matched=0,
                tokens_used=0,
                quality_notes="[]",
                validation_result='{"valid": false}',
                fallback_used=True,
            )


if __name__ == "__main__":
    unittest.main()
