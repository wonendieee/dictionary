import unittest

from scripts.verify_pdf_artifacts import latest_completed_job_query


class VerificationScriptTests(unittest.TestCase):
    def test_latest_job_query_requires_completed_validated_job(self):
        sql, params = latest_completed_job_query("form.pdf")
        self.assertIn("status='completed'", sql.replace(" ", ""))
        self.assertIn("json_extract(validation_result, '$.valid') = 1", sql)
        self.assertEqual(params, ("form.pdf",))


if __name__ == "__main__":
    unittest.main()
