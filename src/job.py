"""Cloud Run Job entry point for document ingestion and embedding backfill."""
from __future__ import annotations

import json
import os

from src.ardiga_cloud import generate_embeddings_batch, mark_reprocess_failed, run_ingestion_job, run_reprocess_job


def main() -> None:
    mode = os.getenv("JOB_MODE", "ingest")
    if mode == "ingest":
        result = run_ingestion_job()
    elif mode == "reprocess":
        try:
            result = run_reprocess_job()
        except Exception as exc:
            mark_reprocess_failed(exc)
            raise
    elif mode == "embeddings":
        result = generate_embeddings_batch()
    else:
        raise ValueError(f"JOB_MODE no soportado: {mode}")
    print(json.dumps(result, ensure_ascii=False, default=str))


if __name__ == "__main__":
    main()
