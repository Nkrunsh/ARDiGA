from unittest import TestCase

from src.query_helpers import escape_lucene_query


class LuceneQueryTests(TestCase):
    def test_escapes_resolution_slash(self) -> None:
        self.assertEqual(escape_lucene_query("2/2012"), "2\\/2012")

    def test_escapes_lucene_operators_in_natural_language(self) -> None:
        self.assertEqual(escape_lucene_query("¿Plan (2024)?"), "¿Plan \\(2024\\)\\?")
