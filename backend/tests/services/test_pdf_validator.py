import tempfile
import unittest
from pathlib import Path

import fitz

from app.services.pdf_validator import validate_bilingual_pdf, validate_translated_pdf


def write_pdf(path: Path, pages: list[str], fontname: str = "helv"):
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_textbox(
                fitz.Rect(72, 72, 520, 720),
                text,
                fontname=fontname,
                fontsize=12,
            )
    doc.save(path)
    doc.close()


class PdfValidatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source.pdf"
        write_pdf(
            self.source,
            ["CMA CGM DALILA 9450624 Deficiency rectified at next port"],
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_rejects_source_language_copy(self):
        output = self.root / "copy.pdf"
        write_pdf(
            output,
            ["CMA CGM DALILA 9450624 Deficiency rectified at next port"],
        )
        result = validate_translated_pdf(
            self.source,
            output,
            target_lang="Simplified Chinese",
            protected_values={
                "ship_names": ["CMA CGM DALILA"],
                "imo_numbers": ["9450624"],
            },
        )
        self.assertFalse(result.valid)
        self.assertIn(
            result.failure_code, {"target_language_missing", "near_source_copy"}
        )

    def test_accepts_visible_chinese_and_protected_values(self):
        output = self.root / "translated.pdf"
        write_pdf(
            output,
            ["CMA CGM DALILA 9450624 缺陷应在下一港口纠正"],
            fontname="china-s",
        )
        result = validate_translated_pdf(
            self.source,
            output,
            target_lang="Simplified Chinese",
            protected_values={
                "ship_names": ["CMA CGM DALILA"],
                "imo_numbers": ["9450624"],
            },
        )
        self.assertTrue(result.valid, result.message)

    def test_rejects_blank_page_and_bad_bilingual_count(self):
        blank = self.root / "blank.pdf"
        write_pdf(blank, [""])
        self.assertEqual(
            validate_translated_pdf(
                self.source,
                blank,
                target_lang="Simplified Chinese",
                protected_values={},
            ).failure_code,
            "blank_page",
        )
        self.assertIn(
            validate_bilingual_pdf(self.source, blank, None).failure_code,
            {"bilingual_page_count", "bilingual_layout", "bilingual_content_missing"},
        )

    def test_accepts_side_by_side_bilingual_layout(self):
        bilingual = self.root / "side-by-side.pdf"
        doc = fitz.open()
        page = doc.new_page(width=1190, height=842)
        page.insert_text((72, 100), "CMA CGM DALILA original inspection report")
        page.insert_text(
            (650, 100),
            "缈昏瘧妫€鏌ユ姤鍛?CMA CGM DALILA",
            fontname="china-s",
        )
        doc.save(bilingual)
        doc.close()
        result = validate_bilingual_pdf(self.source, bilingual, None)
        self.assertTrue(result.valid, result.message)

    def test_requires_target_language_on_each_translatable_page(self):
        source = self.root / "two-source-pages.pdf"
        output = self.root / "one-translated-page.pdf"
        write_pdf(
            source,
            [
                "First page has substantive English instructions for inspection",
                "Second page has substantive English action descriptions",
            ],
        )
        write_pdf(
            output,
            ["第一页包含中文检查说明", "Second page has substantive English action descriptions"],
            fontname="china-s",
        )
        result = validate_translated_pdf(
            source,
            output,
            target_lang="Simplified Chinese",
            protected_values={},
        )
        self.assertEqual(result.failure_code, "page_translation_missing")


if __name__ == "__main__":
    unittest.main()
