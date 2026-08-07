import sqlite3
import unittest

from app.database import create_job, get_job, run_migrations, update_job_progress
from app.services.translation_progress import stage_progress


class StageProgressTests(unittest.TestCase):
    def test_pdfmath_uses_page_fraction(self):
        self.assertAlmostEqual(stage_progress("pdfmath", 1, 2), 0.375)
        self.assertAlmostEqual(stage_progress("pdfmath", 2, 2), 0.60)

    def test_fallback_uses_block_fraction_and_never_reaches_completion(self):
        self.assertAlmostEqual(
            stage_progress("fallback_translation", 18, 31),
            0.783548,
            places=5,
        )
        self.assertEqual(stage_progress("final_validation", 5, 5), 0.99)
        self.assertEqual(stage_progress("completed", 1, 1), 1.0)

    def test_unknown_stage_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown translation stage"):
            stage_progress("made_up", 0, 0)


class ProgressPersistenceTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        run_migrations(self.conn)
        self.job_id = create_job(
            self.conn,
            "form-b.pdf",
            "pdf",
            1024,
            "en",
            "zh",
            "[]",
            '["original"]',
        )

    def tearDown(self):
        self.conn.close()

    def test_progress_is_structured_and_monotonic(self):
        update_job_progress(
            self.conn,
            self.job_id,
            status="processing",
            stage="pdfmath",
            current=1,
            total=2,
            message="PDFMathTranslate 1/2",
        )
        update_job_progress(
            self.conn,
            self.job_id,
            status="processing",
            stage="parsing",
            current=1,
            total=1,
            message="stale parsing update",
        )

        job = get_job(self.conn, self.job_id)
        self.assertAlmostEqual(job["progress"], 0.375)
        self.assertEqual(job["progress_stage"], "pdfmath")
        self.assertEqual(job["progress_current"], 1)
        self.assertEqual(job["progress_total"], 2)
        self.assertEqual(job["progress_message"], "PDFMathTranslate 1/2")

    def test_retry_updates_stage_without_rewinding_percentage(self):
        update_job_progress(
            self.conn,
            self.job_id,
            status="translating",
            stage="final_validation",
            current=0,
            total=3,
            message="First validation failed",
        )
        update_job_progress(
            self.conn,
            self.job_id,
            status="translating",
            stage="fallback_translation",
            current=1,
            total=2,
            message="Retry chunk 1/2",
            allow_retry_update=True,
        )

        job = get_job(self.conn, self.job_id)
        self.assertAlmostEqual(job["progress"], 0.95)
        self.assertEqual(job["progress_stage"], "fallback_translation")
        self.assertEqual(job["progress_current"], 1)
        self.assertEqual(job["progress_total"], 2)


if __name__ == "__main__":
    unittest.main()
