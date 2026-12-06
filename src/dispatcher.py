"""Private Eventarc target with permission to execute the ingestion job only."""
from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException, Request
from google.cloud import run_v2

from src.ardiga_cloud import REGION

app = FastAPI(title="ARDiGA ICID Event Dispatcher", version="0.1.0")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "region": REGION}


@app.post("/events/storage")
async def storage_event(request: Request) -> dict[str, str]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Evento Cloud Storage inválido") from exc
    event_data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    object_name = str(event_data.get("name", ""))
    source_bucket = str(event_data.get("bucket", ""))
    generation = str(event_data.get("generation", ""))
    expected_bucket = os.environ.get("ARDIGA_BUCKET", "")
    if source_bucket != expected_bucket or not object_name.startswith("incoming/ICID/") or not object_name.lower().endswith(".pdf"):
        return {"status": "ignored", "object": object_name}
    project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT")
    job_name = os.environ.get("INGEST_JOB_NAME", "ardiga-icid-ingest")
    if not project:
        raise HTTPException(status_code=500, detail="GOOGLE_CLOUD_PROJECT no está configurado")
    resource = f"projects/{project}/locations/{REGION}/jobs/{job_name}"
    try:
        run_v2.JobsClient().run_job(request=run_v2.RunJobRequest(
            name=resource,
            overrides=run_v2.RunJobRequest.Overrides(container_overrides=[
                run_v2.RunJobRequest.Overrides.ContainerOverride(env=[
                    run_v2.EnvVar(name="GCS_OBJECT", value=object_name),
                    run_v2.EnvVar(name="GCS_GENERATION", value=generation),
                ])
            ]),
        ))
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No se pudo iniciar el job: {type(exc).__name__}") from exc
    return {"status": "dispatched", "object": object_name}
