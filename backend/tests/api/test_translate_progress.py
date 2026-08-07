import unittest

from app.api.translate import _job_dict, _progress_payload


class TranslateProgressPayloadTests(unittest.TestCase):
    def test_payload_contains_real_counter_and_stage(self):
        payload = _progress_payload(
            {
                "progress": 0.375,
                "status": "translating",
                "progress_stage": "pdfmath",
                "progress_current": 1,
                "progress_total": 2,
                "progress_message": "PDF page 1/2",
                "fallback_used": 0,
            }
        )
        self.assertEqual(
            payload,
            {
                "progress": 0.375,
                "status": "translating",
                "stage": "pdfmath",
                "current": 1,
                "total": 2,
                "message": "PDF page 1/2",
                "fallback_used": False,
            },
        )

    def test_invalid_pdf_has_no_download_links(self):
        response = _job_dict(
            {
                "id": 7,
                "filename": "form.pdf",
                "file_type": "pdf",
                "file_size_bytes": 100,
                "source_lang": "en",
                "target_lang": "zh",
                "status": "completed",
                "progress": 1.0,
                "progress_stage": "completed",
                "progress_current": 1,
                "progress_total": 1,
                "progress_message": "Translation complete",
                "fallback_used": 0,
                "validation_result": '{"valid": false}',
                "error_message": None,
                "output_original_path": "translated.pdf",
                "output_bilingual_path": None,
                "parsed_text": "[]",
                "total_terms_matched": 0,
                "llm_tokens_used": 0,
                "quality_notes": "[]",
                "created_at": "now",
                "completed_at": "now",
            }
        )
        self.assertEqual(response["downloads"], {})
        self.assertFalse(response["validation_result"]["valid"])


if __name__ == "__main__":
    unittest.main()
