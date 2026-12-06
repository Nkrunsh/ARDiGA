import unittest

from src.review_drafts import InvalidReviewChange, apply_review_changes
from src.review_drafts import verify_review_support


class ReviewDraftTests(unittest.TestCase):
    def setUp(self):
        self.manifest = {
            "metadata": {"resolution_number_normalized": "02/2012", "title": "Título"},
            "assertions": [{"predicate": "HAS_COURSE", "value": "Matemática", "evidence": {"quote": "Matemática I"}}],
            "content": {"tables": [{"columns": ["Asignatura"], "rows": [{"cells": [{"text": "Matemática"}]}]}],
                        "blocks": [{"text": "texto inmutable", "page": 1}]},
            "evidence": {"resolution_number": {"quote": "02/2012", "page": 1}},
        }

    def test_edits_existing_values_and_keeps_evidence(self):
        updated, audit = apply_review_changes(self.manifest, [
            {"path": "/metadata/title", "value": "Título corregido"},
            {"path": "/assertions/0/value", "value": "Matemática I"},
            {"path": "/content/tables/0/rows/0/cells/0/text", "value": "Matemática I"},
        ])
        self.assertEqual(updated["metadata"]["title"], "Título corregido")
        self.assertEqual(updated["evidence"], self.manifest["evidence"])
        self.assertEqual(len(audit), 3)
        self.assertEqual(self.manifest["metadata"]["title"], "Título")

    def test_edits_scalar_cells_without_changing_row_shape(self):
        manifest = {"content": {"tables": [{"columns": ["A"], "rows": [["valor"]]}]}}
        updated, _ = apply_review_changes(manifest, [
            {"path": "/content/tables/0/rows/0/cells/0/text", "value": "corregido"},
        ])
        self.assertEqual(updated["content"]["tables"][0]["rows"], [["corregido"]])

    def test_rejects_evidence_and_structure_changes(self):
        for path, value in [
            ("/evidence/resolution_number/quote", "03/2012"),
            ("/assertions/1/value", "Nueva afirmación"),
            ("/content/tables/0/rows/0/cells/0", "reemplazar celda completa"),
            ("/content/tables/0/columns/0", "Nueva columna"),
        ]:
            with self.subTest(path=path), self.assertRaises(InvalidReviewChange):
                apply_review_changes(self.manifest, [{"path": path, "value": value}])

    def test_rejects_type_changes_and_duplicate_paths(self):
        with self.assertRaises(InvalidReviewChange):
            apply_review_changes(self.manifest, [{"path": "/metadata/title", "value": ["cambio"]}])
        with self.assertRaises(InvalidReviewChange):
            apply_review_changes(self.manifest, [
                {"path": "/metadata/title", "value": "Uno"},
                {"path": "/metadata/title", "value": "Dos"},
            ])

    def test_approval_requires_resolution_quote_to_support_2023_case(self):
        original = {
            "metadata": {"resolution_number_normalized": "02/2012"},
            "evidence": {"resolution_number": {"quote": "Resolución 02/2012"}},
            "content": {"full_text": "Resolución 02/2012; texto del decreto."},
        }
        corrected = {**original, "metadata": {"resolution_number_normalized": "70/2023"}}
        with self.assertRaisesRegex(ValueError, "resolución corregida"):
            verify_review_support(original, corrected, [])

    def test_approval_accepts_resolution_only_when_original_quote_supports_it(self):
        original = {
            "metadata": {"resolution_number_normalized": "02/2012"},
            "evidence": {"resolution_number": {"quote": "Resolución N° 70/2023"}},
            "content": {"full_text": "Resolución N° 70/2023; texto del decreto."},
        }
        corrected = {**original, "metadata": {"resolution_number_normalized": "70/2023"}}
        verify_review_support(original, corrected, [])

    def test_approval_ignores_a_change_later_reverted_to_original(self):
        original = {
            "metadata": {"resolution_number_normalized": "70/2023"},
            "evidence": {"resolution_number": {"quote": "70/2023"}},
            "content": {"full_text": "70/2023", "tables": [{"rows": [["dato original"]]}]},
            "assertions": [],
        }
        audit = [{"changes": [{"path": "/content/tables/0/rows/0/cells/0/text", "after": "OCR errado"}]},
                 {"changes": [{"path": "/content/tables/0/rows/0/cells/0/text", "after": "dato original"}]}]
        verify_review_support(original, original, audit)


if __name__ == "__main__":
    unittest.main()
