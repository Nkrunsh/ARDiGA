from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.request import Request, urlopen

from src import local_query_app as local_app


class LocalQueryAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db = local_app.DB_PATH
        self.original_limit = local_app.DAILY_LIMIT
        local_app.DB_PATH = Path(self.temp_dir.name) / "metrics.sqlite3"
        local_app.DAILY_LIMIT = 1
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), local_app.QueryHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        local_app.DB_PATH = self.original_db
        local_app.DAILY_LIMIT = self.original_limit
        self.temp_dir.cleanup()

    def test_query_returns_citations_and_only_records_metrics(self) -> None:
        mocked_response = MagicMock()
        mocked_response.__enter__.return_value = mocked_response
        mocked_response.status = 200
        mocked_response.read.return_value = json.dumps({
            "answer": "Respuesta ICID",
            "citations": [{"documentId": "ICID_2012-2", "page": 3}],
        }).encode()
        with patch.object(local_app, "urlopen", return_value=mocked_response):
            request = Request(
                f"{self.base_url}/api/ask",
                data=json.dumps({"query": "Consulta sobre ICID", "top_k": 8}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request) as response:
                payload = json.loads(response.read())
        self.assertEqual(payload["answer"], "Respuesta ICID")
        self.assertEqual(len(payload["citations"]), 1)
        self.assertEqual(local_app._usage()["used"], 1)
        conn = local_app._connect()
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(query_metrics)")}
            stored = conn.execute("SELECT outcome,citation_count FROM query_metrics").fetchone()
        finally:
            conn.close()
        self.assertNotIn("query", columns)
        self.assertEqual(stored, ("ok", 1))

    def test_daily_cap_rejects_additional_attempt(self) -> None:
        mocked_response = MagicMock()
        mocked_response.__enter__.return_value = mocked_response
        mocked_response.status = 200
        mocked_response.read.return_value = b'{"answer":"ok","citations":[]}'
        with patch.object(local_app, "urlopen", return_value=mocked_response):
            first = Request(
                f"{self.base_url}/api/ask", data=b'{"query":"Primera pregunta","top_k":8}',
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urlopen(first) as response:
                self.assertEqual(response.status, 200)
            second = Request(
                f"{self.base_url}/api/ask", data=b'{"query":"Segunda pregunta","top_k":8}',
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with self.assertRaises(Exception) as caught:
                try:
                    urlopen(second)
                except Exception as exc:
                    if hasattr(exc, "close"):
                        exc.close()
                    raise
        self.assertEqual(getattr(caught.exception, "code", None), 429)
        self.assertEqual(mocked_response.__enter__.call_count, 1)


if __name__ == "__main__":
    unittest.main()
