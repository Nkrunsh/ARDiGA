import json
import unittest
from pathlib import Path

import jsonschema

from src.ardiga_ingest import build_canonical_manifest, normalize_resolution


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "schemas" / "manifest.schema.json").read_text(encoding="utf-8"))


class ManifestContractTests(unittest.TestCase):
    def test_resolution_is_normalized_without_using_filename_as_authority(self):
        self.assertEqual(normalize_resolution(" 70 / 2023 "), "70/2023")
        self.assertEqual(normalize_resolution("2023-70"), "70/2023")
        self.assertIsNone(normalize_resolution("resolución ilegible"))

    def test_grounded_assertion_produces_valid_manifest(self):
        extraction = {
            "page_count": 1,
            "pages": [1],
            "blocks": [{
                "ordinal": 0,
                "kind": "paragraph",
                "text": "Decreto de Rectoría N° 70/2023. La titulación requiere examen de grado.",
                "page": 1,
                "bbox": [0, 0, 100, 30],
                "article_number": "4",
            }],
            "tables": [],
        }
        candidate = {
            "metadata": {"resolution_number_raw": "70/2023"},
            "evidence": {"resolution_number": {
                "quote": "70/2023", "page": 1, "bbox": [0, 0, 100, 30], "confidence": 0.99,
            }},
            "assertions": [{
                "subject": "Plan 2024",
                "predicate": "HAS_EGRESS_RULE",
                "value": "La titulación requiere examen de grado",
                "evidence": {
                    "quote": "La titulación requiere examen de grado",
                    "page": 1,
                    "bbox": [0, 0, 100, 30],
                },
            }],
        }
        manifest, reasons = build_canonical_manifest(
            candidate, extraction, Path("ICID_2023-70.pdf"), "a" * 64,
        )
        self.assertFalse(reasons)
        jsonschema.validate(manifest, SCHEMA)
        self.assertEqual(manifest["document_id"], "resolution:70/2023")
        self.assertEqual(manifest["assertions"][0]["predicate"], "HAS_EGRESS_RULE")

    def test_unverified_assertion_requires_review(self):
        extraction = {"blocks": [{"page": 1, "text": "Decreto 70/2023"}], "tables": []}
        candidate = {
            "metadata": {"resolution_number_raw": "70/2023"},
            "evidence": {"resolution_number": {"quote": "70/2023", "page": 1}},
            "assertions": [{"predicate": "INVENTED_RELATION", "evidence": {"quote": "no está en la fuente", "page": 1}}],
        }
        manifest, reasons = build_canonical_manifest(
            candidate, extraction, Path("ICID_2023-70.pdf"), "b" * 64,
        )
        self.assertTrue(manifest["review"]["required"])
        self.assertTrue(any("predicado" in reason for reason in reasons))
        self.assertTrue(any("verificar" in reason for reason in reasons))
        jsonschema.validate(manifest, SCHEMA)


if __name__ == "__main__":
    unittest.main()
