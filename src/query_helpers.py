"""Small pure helpers used by the GraphRAG query path."""
from __future__ import annotations

import re

LUCENE_SPECIAL = re.compile(r"([+\-&|!(){}\[\]^\"~*?:\\/])")


def escape_lucene_query(value: str) -> str:
    """Escape Lucene operators so legal identifiers and questions parse as text."""
    return LUCENE_SPECIAL.sub(r"\\\1", value)
