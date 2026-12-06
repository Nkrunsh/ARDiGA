"""Standard-library local UI/API for evaluating the private ARDiGA query API."""
from __future__ import annotations

import json
import os
import re
import csv
import io
import sqlite3
import time
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


UI_DIR = Path(__file__).resolve().parent / "query_ui"
UPSTREAM_URL = os.getenv("ARDIGA_QUERY_UPSTREAM", "http://127.0.0.1:8081").rstrip("/")
DAILY_LIMIT = max(1, int(os.getenv("ARDIGA_DAILY_QUERY_LIMIT", "20")))
DB_PATH = Path(os.getenv(
    "ARDIGA_QUERY_METRICS_DB",
    str(Path(__file__).resolve().parent.parent / ".ardiga-local" / "query-metrics.sqlite3"),
))
MAX_REQUEST_BYTES = 16_384


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS query_metrics ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, "
        "created_at TEXT NOT NULL, elapsed_ms INTEGER, outcome TEXT NOT NULL, "
        "http_status INTEGER, citation_count INTEGER NOT NULL DEFAULT 0)"
    )
    return conn


def _reserve_daily_slot() -> int:
    today = date.today().isoformat()
    conn = _connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        count = conn.execute("SELECT COUNT(*) FROM query_metrics WHERE day=?", (today,)).fetchone()[0]
        if count >= DAILY_LIMIT:
            conn.rollback()
            raise RuntimeError("DAILY_LIMIT")
        cursor = conn.execute(
            "INSERT INTO query_metrics(day, created_at, outcome) VALUES(?,?,?)",
            (today, datetime.now(timezone.utc).isoformat(), "in_progress"),
        )
        conn.commit()
        return int(cursor.lastrowid)
    finally:
        conn.close()


def _finish_metric(row_id: int, *, elapsed_ms: int, outcome: str, status: int, citations: int = 0) -> None:
    conn = _connect()
    try:
        conn.execute(
            "UPDATE query_metrics SET elapsed_ms=?, outcome=?, http_status=?, citation_count=? WHERE id=?",
            (elapsed_ms, outcome, status, citations, row_id),
        )
    finally:
        conn.close()


def _usage() -> dict[str, object]:
    today = date.today().isoformat()
    conn = _connect()
    try:
        used = int(conn.execute("SELECT COUNT(*) FROM query_metrics WHERE day=?", (today,)).fetchone()[0])
        rows = conn.execute(
            "SELECT COUNT(*), COALESCE(AVG(elapsed_ms),0), COALESCE(SUM(citation_count),0), "
            "SUM(CASE WHEN outcome='error' THEN 1 ELSE 0 END) "
            "FROM query_metrics WHERE day=? AND outcome<>'in_progress'", (today,)
        ).fetchone()
        return {
            "date": today, "used": used, "limit": DAILY_LIMIT,
            "remaining": max(0, DAILY_LIMIT - used), "completed": int(rows[0]),
            "average_latency_ms": round(float(rows[1])), "citations": int(rows[2]),
            "errors": int(rows[3] or 0),
        }
    finally:
        conn.close()


def _safe_host(host: str | None) -> bool:
    return host is not None and host.split(":", 1)[0].lower() in {"127.0.0.1", "localhost"}


class QueryHandler(BaseHTTPRequestHandler):
    server_version = "ARDiGA-Local/0.1"

    def log_message(self, fmt: str, *args: object) -> None:
        # Avoid writing question text or request payloads to the terminal log.
        print(f"{self.log_date_time_string()} {self.client_address[0]} {fmt % args}")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, object]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8")

    def _host_is_local(self) -> bool:
        if not _safe_host(self.headers.get("Host")):
            self._json(HTTPStatus.FORBIDDEN, {"detail": "Solo se permite acceso local."})
            return False
        origin = self.headers.get("Origin")
        if origin:
            origin_host = re.sub(r"^https?://", "", origin, flags=re.I).split("/", 1)[0]
            if not _safe_host(origin_host):
                self._json(HTTPStatus.FORBIDDEN, {"detail": "Origen no permitido."})
                return False
        return True

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._host_is_local():
            return
        if self.path == "/":
            self._file("index.html", "text/html; charset=utf-8")
        elif self.path == "/assets/styles.css":
            self._file("styles.css", "text/css; charset=utf-8")
        elif self.path == "/assets/app.js":
            self._file("app.js", "text/javascript; charset=utf-8")
        elif self.path == "/api/usage":
            self._json(HTTPStatus.OK, _usage())
        elif self.path == "/api/metrics.csv":
            self._metrics_csv()
        elif self.path == "/api/health":
            try:
                req = Request(f"{UPSTREAM_URL}/health", headers={"Accept": "application/json"})
                with urlopen(req, timeout=8) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self._json(HTTPStatus.OK, {"status": "ok", "upstream": payload.get("status", "unknown")})
            except (HTTPError, URLError, TimeoutError, ValueError):
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"detail": "No se pudo conectar con el proxy de Cloud Run."})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"detail": "Ruta no encontrada."})

    def _file(self, name: str, content_type: str) -> None:
        body = (UI_DIR / name).read_bytes()
        self._send(HTTPStatus.OK, body, content_type)

    def _metrics_csv(self) -> None:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT created_at,day,elapsed_ms,outcome,http_status,citation_count "
                "FROM query_metrics ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["created_at_utc", "local_day", "elapsed_ms", "outcome", "http_status", "citation_count"])
        writer.writerows(rows)
        self._send(HTTPStatus.OK, output.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        if not self._host_is_local():
            return
        if self.path != "/api/ask":
            self._json(HTTPStatus.NOT_FOUND, {"detail": "Ruta no encontrada."})
            return
        if self.headers.get_content_type() != "application/json":
            self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"detail": "El cuerpo debe ser JSON."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("Tamaño de solicitud inválido.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            query = payload.get("query") if isinstance(payload, dict) else None
            top_k = payload.get("top_k", 8) if isinstance(payload, dict) else 8
            if not isinstance(query, str) or not 3 <= len(query.strip()) <= 6000:
                raise ValueError("La consulta debe tener entre 3 y 6.000 caracteres.")
            if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 20:
                raise ValueError("top_k debe ser un entero entre 1 y 20.")
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError, AttributeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"detail": str(exc) or "Solicitud inválida."})
            return

        try:
            row_id = _reserve_daily_slot()
        except RuntimeError as exc:
            if str(exc) == "DAILY_LIMIT":
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {"detail": f"Se alcanzó el límite local de {DAILY_LIMIT} consultas de hoy."})
            else:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"detail": "No se pudo registrar el uso local."})
            return

        started = time.monotonic()
        request = Request(
            f"{UPSTREAM_URL}/ask",
            data=json.dumps({"query": query.strip(), "top_k": top_k}, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST",
        )
        try:
            with urlopen(request, timeout=120) as response:
                result = json.loads(response.read().decode("utf-8"))
                status = response.status
            if not isinstance(result, dict) or not isinstance(result.get("answer"), str):
                raise ValueError("La API devolvió una respuesta con formato inesperado.")
            citations = result.get("citations") if isinstance(result.get("citations"), list) else []
            _finish_metric(row_id, elapsed_ms=round((time.monotonic() - started) * 1000), outcome="ok", status=status, citations=len(citations))
            self._json(HTTPStatus.OK, {"answer": result["answer"], "citations": citations})
        except HTTPError as exc:
            _finish_metric(row_id, elapsed_ms=round((time.monotonic() - started) * 1000), outcome="error", status=exc.code)
            detail = f"La API de consulta respondió HTTP {exc.code}."
            try:
                value = json.loads(exc.read().decode("utf-8")).get("detail")
                if isinstance(value, str):
                    detail = value
            except (ValueError, AttributeError):
                pass
            self._json(HTTPStatus.BAD_GATEWAY, {"detail": detail})
        except (URLError, TimeoutError, ValueError, json.JSONDecodeError):
            _finish_metric(row_id, elapsed_ms=round((time.monotonic() - started) * 1000), outcome="error", status=0)
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"detail": "No se pudo completar la consulta. Revisa la conexión al proxy de Cloud Run."})


def main() -> None:
    host = "127.0.0.1"
    port = int(os.getenv("ARDIGA_LOCAL_PORT", "8080"))
    server = ThreadingHTTPServer((host, port), QueryHandler)
    print(f"ARDiGA local: http://{host}:{port}")
    print(f"Límite: {DAILY_LIMIT} consultas por fecha local; métricas: {DB_PATH}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nCerrando ARDiGA local…")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
