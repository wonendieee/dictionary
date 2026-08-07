import unittest

from app.services.pdf_parser import _Line, _looks_like_cover_metadata, _same_visual_line
from app.services.protected_values import extract_protected_values, missing_protected_values


def line(text: str, x0: float, x1: float) -> _Line:
    return _Line(
        text=text,
        bbox=(x0, 100.0, x1, 112.0),
        min_size=10.0,
        max_size=10.0,
        fonts={"Arial"},
        bold=False,
        math_font=False,
    )


class ProtectedValueTests(unittest.TestCase):
    def test_extracts_form_values_without_treating_prose_as_identifier(self):
        text = (
            "name of ship CMA CGM DALILA IMO number 9450624 date 21.07.2026 "
            "code 13103 E-mail China_psc@msa.gov.cn Tel +86-10-6529-2876 "
            "LI NING, CHEN MAOSHENG (duly authorized PSCO)"
        )

        values = extract_protected_values(text)

        self.assertIn("CMA CGM DALILA", values["ship_names"])
        self.assertIn("9450624", values["imo_numbers"])
        self.assertIn("21.07.2026", values["dates"])
        self.assertIn("13103", values["codes"])
        self.assertIn("LI NING, CHEN MAOSHENG", values["person_names"])
        self.assertIn("+86-10-6529-2876", values["contacts"])
        self.assertEqual(
            missing_protected_values(
                values,
                "船名 CMA CGM DALILA，IMO 9450624，日期 21.07.2026，代码 13103，"
                "China_psc@msa.gov.cn，电话 +86-10-6529-2876，"
                "LI NING, CHEN MAOSHENG（授权检查官）",
            ),
            [],
        )

    def test_reports_a_missing_protected_value(self):
        values = {"ship_names": ["CMA CGM DALILA"], "imo_numbers": ["9450624"]}
        self.assertEqual(
            missing_protected_values(values, "船舶 CMA CGM DALILA"),
            ["9450624"],
        )

    def test_accepts_pdf_control_separators_inside_protected_values(self):
        values = {
            "ship_names": ["CMA CGM DALILA"],
            "person_names": ["GHITA CONSTANTIN"],
        }
        self.assertEqual(
            missing_protected_values(
                values,
                "CMA\x03CGM\x03DALILA\nGHITA\x03CONSTANTIN",
            ),
            [],
        )

    def test_does_not_treat_signature_label_as_a_person_name(self):
        values = extract_protected_values(
            "Signature (duly authorized PSCO)"
        )
        self.assertEqual(values["person_names"], [])

    def test_extracts_form_names_and_does_not_join_table_numbers_as_phone(self):
        text = (
            "2 name ofship\n3 flag of ship\nCMA CGM DALILA Malta\n"
            "name\nsignature\nGHITA CONSTANTIN\n"
            "Signature (duly authorizedPSCO ofreporting authority) "
            "LI NING,CHEN MAOSHENG\n"
            "Telephone: +86-10-6529-2876\n"
            "2030\n2\n2  502"
        )
        values = extract_protected_values(text)
        self.assertIn("CMA CGM DALILA", values["ship_names"])
        self.assertIn("GHITA CONSTANTIN", values["person_names"])
        self.assertIn("LI NING,CHEN MAOSHENG", values["person_names"])
        self.assertEqual(values["contacts"], ["+86-10-6529-2876"])
        self.assertNotIn("86-10-6529", values["dates"])

    def test_separates_columns_with_a_large_horizontal_gap(self):
        self.assertFalse(
            _same_visual_line(
                line("Deficiency rectified", 120, 220),
                line("Competent authority informed", 400, 540),
            )
        )
        self.assertTrue(
            _same_visual_line(
                line("Deficiency", 120, 170), line("rectified", 176, 220)
            )
        )

    def test_single_fax_label_is_not_cover_metadata(self):
        self.assertFalse(_looks_like_cover_metadata("Fax: +86-10-6529-2875"))
        self.assertTrue(
            _looks_like_cover_metadata(
                "4 ALBERT EMBANKMENT LONDON SE1 Telephone: +44"
            )
        )


if __name__ == "__main__":
    unittest.main()
