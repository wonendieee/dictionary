import inspect
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

from app.services.pdfmath_adapter import (
    _parse_worker_event,
    _pdf2zh_runtime_python,
    _restore_missing_protected_values,
    _with_page_progress,
    translate_pdf_with_pdfmath,
)


class PdfMathProgressTests(unittest.TestCase):
    def test_progress_iterator_reports_each_completed_page(self):
        events = []
        values = list(
            _with_page_progress(
                ["p1", "p2"],
                2,
                lambda current, total: events.append((current, total)),
            )
        )
        self.assertEqual(values, ["p1", "p2"])
        self.assertEqual(events, [(1, 2), (2, 2)])

    def test_public_adapter_accepts_progress_callback(self):
        self.assertIn(
            "progress_callback",
            inspect.signature(translate_pdf_with_pdfmath).parameters,
        )

    def test_runtime_python_prefers_explicit_supported_interpreter(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "python.exe"
            runtime.touch()
            with patch.dict(os.environ, {"PDF2ZH_PYTHON": str(runtime)}):
                self.assertEqual(_pdf2zh_runtime_python(), runtime)

    def test_worker_progress_event_is_parsed(self):
        self.assertEqual(
            _parse_worker_event(
                'PDF2ZH_EVENT {"type":"progress","current":1,"total":2}'
            ),
            {"type": "progress", "current": 1, "total": 2},
        )

    def test_non_worker_output_is_ignored(self):
        self.assertIsNone(_parse_worker_event("Translating pages..."))

    def test_restores_missing_code_at_source_coordinates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.pdf"
            output = root / "output.pdf"

            source_doc = fitz.open()
            page = source_doc.new_page()
            page.insert_text((120, 250), "13103", fontsize=8)
            page.insert_text((180, 250), "Fuel oil drain valve is seized", fontsize=8)
            source_doc.save(source)
            source_doc.close()

            output_doc = fitz.open()
            page = output_doc.new_page()
            page.insert_text((180, 250), "鐕冩补娉勬斁闃€鍗℃", fontname="china-s", fontsize=8)
            output_doc.save(output)
            output_doc.close()

            restored = _restore_missing_protected_values(source, output)

            self.assertEqual(restored, ["13103"])
            with fitz.open(output) as repaired:
                self.assertIn("13103", repaired[0].get_text())


if __name__ == "__main__":
    unittest.main()
