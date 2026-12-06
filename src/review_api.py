"""IAP-protected review UI and API for ICID document extractions."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import jwt
import jsonschema
import yaml
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from google.api_core.exceptions import PreconditionFailed
from google.cloud.exceptions import NotFound
from neo4j import GraphDatabase
from pydantic import BaseModel, ConfigDict, Field

from src.ardiga_cloud import (
    BUCKET,
    NEO4J_PASSWORD,
    NEO4J_URI,
    NEO4J_USERNAME,
    REGION,
    approve_gcs_manifest,
    gcs_client,
    utc_now,
)
from src.review_drafts import MAX_REVIEW_CHANGES, InvalidReviewChange, apply_review_changes

PROJECT_NUMBER = "419480973173"
IAP_AUDIENCE = __import__("os").getenv(
    "IAP_AUDIENCE",
    f"/projects/{PROJECT_NUMBER}/locations/{REGION}/services/ardiga-review",
)
IAP_ISSUER = "https://cloud.google.com/iap"
IAP_JWKS_URL = "https://www.gstatic.com/iap/verify/public_key-jwk"
IAP_JWKS_CLIENT = jwt.PyJWKClient(IAP_JWKS_URL, cache_keys=True, lifespan=300)
UI_DIR = Path(__file__).resolve().parent / "review_ui"
SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schemas" / "manifest.schema.json"
SHA_RE = re.compile(r"^[a-f0-9]{64}$")

app = FastAPI(title="ARDiGA ICID Review", version="0.2.0")
app.mount("/assets", StaticFiles(directory=UI_DIR), name="review-assets")


class DraftChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=500)
    value: Any


class DraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^(0|[1-9][0-9]{0,30})$")
    note: str = Field(default="", max_length=2000)
    changes: list[DraftChange] = Field(min_length=1, max_length=MAX_REVIEW_CHANGES)


class DraftFromRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_generation: str = Field(pattern=r"^(0|[1-9][0-9]{0,30})$")
    etl_version: str = Field(pattern=r"^[A-Za-z0-9._-]{1,40}$")
    run_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,80}$")
    note: str = Field(default="", max_length=2000)


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    expected_generation: str = Field(default="0", pattern=r"^(0|[1-9][0-9]{0,30})$")
    note: str = Field(min_length=2, max_length=2000)
    # Legacy clients may still send reviewer; it is intentionally ignored.
    reviewer: str | None = Field(default=None, max_length=200)


def _iap_identity(request: Request) -> str:
    assertion = request.headers.get("x-goog-iap-jwt-assertion")
    if not assertion:
        raise HTTPException(status_code=401, detail="Se requiere una identidad autenticada por IAP")
    try:
        signing_key = IAP_JWKS_CLIENT.get_signing_key_from_jwt(assertion).key
        claims = jwt.decode(
            assertion,
            signing_key,
            algorithms=["ES256"],
            audience=IAP_AUDIENCE,
            issuer=IAP_ISSUER,
            options={"require": ["email", "exp", "iss", "aud", "sub"]},
            leeway=30,
        )
        email = claims.get("email")
        if not isinstance(email, str) or "@" not in email:
            raise ValueError("IAP no incluyó un correo válido")
        return email
    except Exception as exc:
        raise HTTPException(status_code=401, detail="La identidad IAP no es válida") from exc


def _validate_sha(sha: str) -> None:
    if not SHA_RE.fullmatch(sha):
        raise HTTPException(status_code=400, detail="sha debe ser un SHA-256 hexadecimal")


def _review_state(sha: str) -> str | None:
    with GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD)) as driver, driver.session() as session:
        row = session.run(
            "MATCH (i:IngestionRecord {sha256:$sha}) RETURN i.status AS status",
            sha=sha,
        ).single()
        return row["status"] if row else None


def _load_original_manifest(bucket: Any, sha: str) -> dict[str, Any]:
    original_blob = bucket.blob(f"staging/{sha}/manifest.yaml")
    if not original_blob.exists():
        raise FileNotFoundError(f"No existe manifiesto staged para {sha}")
    original = yaml.safe_load(original_blob.download_as_text())
    if not isinstance(original, dict) or original.get("document_version_id") != sha:
        raise ValueError("El manifiesto no coincide con el SHA de la versión")
    return original


def _load_review_bundle(sha: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    bucket = gcs_client().bucket(BUCKET)
    original = _load_original_manifest(bucket, sha)
    draft_blob = bucket.blob(f"staging/{sha}/review/draft.json")
    try:
        draft_blob.reload()
        wrapper = json.loads(draft_blob.download_as_text())
        manifest = wrapper["manifest"]
        generation = str(draft_blob.generation)
        if not isinstance(manifest, dict) or manifest.get("document_version_id") != sha:
            raise ValueError("El borrador no coincide con el SHA de la versión")
        return original, wrapper, generation
    except NotFound:
        return original, {"manifest": original, "revision": 0, "audit": []}, "0"


def _candidate_runs(bucket: Any, sha: str) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    prefix = f"staging/{sha}/runs/"
    for blob in bucket.list_blobs(prefix=prefix):
        if not blob.name.endswith("/run.json"):
            continue
        try:
            run = json.loads(blob.download_as_text())
        except (ValueError, UnicodeDecodeError):
            continue
        if run.get("status") != "COMPLETE":
            continue
        for key in list(run):
            if key.endswith("_uri"):
                run.pop(key, None)
        runs.append(run)
    return sorted(runs, key=lambda item: item.get("completed_at", ""), reverse=True)


def _load_candidate_manifest(bucket: Any, sha: str, etl_version: str, run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", etl_version) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", run_id):
        raise ValueError("Identificador de ejecución no válido")
    prefix = f"staging/{sha}/runs/{etl_version}/{run_id}"
    run_blob = bucket.blob(f"{prefix}/run.json")
    manifest_blob = bucket.blob(f"{prefix}/manifest.yaml")
    if not run_blob.exists() or not manifest_blob.exists():
        raise FileNotFoundError("No existe el candidato de reproceso")
    run = json.loads(run_blob.download_as_text())
    if run.get("status") != "COMPLETE" or run.get("sha256") != sha:
        raise ValueError("La ejecución no está completa o no corresponde al documento")
    manifest = yaml.safe_load(manifest_blob.download_as_text())
    if not isinstance(manifest, dict) or manifest.get("document_version_id") != sha:
        raise ValueError("El manifiesto candidato no coincide con el documento")
    return run, manifest


def _browser_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Hide storage object URIs from the browser; evidence is served through this API."""
    safe = json.loads(json.dumps(manifest))
    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items() if not key.casefold().endswith("_uri")}
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value
    return scrub(safe)


def _schema_validate(manifest: dict[str, Any]) -> None:
    jsonschema.validate(manifest, json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


@app.get("/", include_in_schema=False)
def review_home(_reviewer: str = Depends(_iap_identity)) -> FileResponse:
    return FileResponse(UI_DIR / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "region": REGION}


@app.get("/session")
def session_identity(reviewer: str = Depends(_iap_identity)) -> dict[str, str]:
    return {"email": reviewer}


@app.get("/ingestions")
def list_ingestions(
    status: str = Query(default="REVIEW_REQUIRED", pattern="^(REVIEW_REQUIRED|APPROVED|FAILED|PUBLISHED)$"),
    limit: int = Query(default=50, ge=1, le=200),
    _reviewer: str = Depends(_iap_identity),
) -> dict[str, Any]:
    try:
        with GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD)) as driver, driver.session() as session:
            rows = session.run(
                "MATCH (i:IngestionRecord {status:$status}) "
                "RETURN i.sha256 AS sha256,i.documentId AS documentId,i.filename AS filename, "
                "i.reviewReasonsJson AS reviewReasonsJson,i.updatedAt AS updatedAt "
                "ORDER BY i.updatedAt DESC LIMIT $limit", status=status, limit=limit,
            )
            items = []
            for row in rows:
                item = dict(row)
                if item.get("updatedAt") is not None:
                    item["updatedAt"] = str(item["updatedAt"])
                items.append(item)
            return {"items": items}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible listar ingestas: {type(exc).__name__}") from exc


@app.get("/ingestions/{sha}")
def get_ingestion_detail(sha: str, _reviewer: str = Depends(_iap_identity)) -> dict[str, Any]:
    _validate_sha(sha)
    try:
        state = _review_state(sha)
        if state != "REVIEW_REQUIRED":
            raise HTTPException(status_code=404 if state is None else 409, detail="El documento no está pendiente de revisión")
        original, wrapper, generation = _load_review_bundle(sha)
        bucket = gcs_client().bucket(BUCKET)
        candidate_runs = _candidate_runs(bucket, sha)
        review_baseline = original
        selected_candidate = wrapper.get("candidate_run")
        if selected_candidate:
            _, review_baseline = _load_candidate_manifest(
                bucket, sha, str(selected_candidate.get("etl_version", "")), str(selected_candidate.get("run_id", "")))
        return {
            "sha256": sha,
            "originalManifest": _browser_manifest(review_baseline),
            "manifest": _browser_manifest(wrapper["manifest"]),
            "draftGeneration": generation,
            "draftRevision": int(wrapper.get("revision", 0)),
            "audit": wrapper.get("audit", []),
            "candidateRuns": candidate_runs,
            "selectedCandidate": wrapper.get("candidate_run"),
        }
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible cargar la revisión: {type(exc).__name__}") from exc


@app.patch("/ingestions/{sha}/draft")
def save_review_draft(sha: str, request: DraftRequest, reviewer: str = Depends(_iap_identity)) -> dict[str, Any]:
    _validate_sha(sha)
    try:
        if _review_state(sha) != "REVIEW_REQUIRED":
            raise HTTPException(status_code=409, detail="El documento ya no está pendiente de revisión")
        gcs = gcs_client()
        bucket = gcs.bucket(BUCKET)
        original = _load_original_manifest(bucket, sha)
        draft_blob = bucket.blob(f"staging/{sha}/review/draft.json")
        try:
            draft_blob.reload()
            current_generation = str(draft_blob.generation)
            wrapper = json.loads(draft_blob.download_as_text())
        except NotFound:
            current_generation = "0"
            wrapper = {"manifest": original, "revision": 0, "audit": []}
        if request.expected_generation != current_generation:
            raise HTTPException(status_code=409, detail="El borrador fue actualizado por otra sesión")

        updated, changes = apply_review_changes(wrapper["manifest"], [change.model_dump() for change in request.changes])
        _schema_validate(updated)
        now = datetime.now(timezone.utc).isoformat()
        revision = int(wrapper.get("revision", 0)) + 1
        audit_entry = {
            "revision": revision,
            "reviewer": reviewer,
            "updated_at": now,
            "note": request.note,
            "changes": changes,
        }
        audit = list(wrapper.get("audit", []))
        audit.append(audit_entry)
        new_wrapper = {
            "manifest": updated,
            "revision": revision,
            "updated_at": now,
            "updated_by": reviewer,
            "note": request.note,
            "audit": audit,
        }
        if wrapper.get("candidate_run"):
            new_wrapper["candidate_run"] = wrapper["candidate_run"]
        expected_generation = 0 if current_generation == "0" else int(current_generation)
        try:
            draft_blob.upload_from_string(
                json.dumps(new_wrapper, ensure_ascii=False),
                content_type="application/json",
                if_generation_match=expected_generation,
            )
            draft_blob.reload()
        except PreconditionFailed as exc:
            raise HTTPException(status_code=409, detail="El borrador fue actualizado por otra sesión") from exc
        return {"sha256": sha, "draftGeneration": str(draft_blob.generation), "draftRevision": revision, "updatedAt": now}
    except HTTPException:
        raise
    except InvalidReviewChange as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except jsonschema.ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"El manifiesto corregido no cumple el contrato: {exc.message}") from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible guardar el borrador: {type(exc).__name__}") from exc


@app.post("/ingestions/{sha}/draft/from-run")
def use_candidate_run(sha: str, request: DraftFromRunRequest, reviewer: str = Depends(_iap_identity)) -> dict[str, Any]:
    _validate_sha(sha)
    try:
        if _review_state(sha) != "REVIEW_REQUIRED":
            raise HTTPException(status_code=409, detail="El documento ya no está pendiente de revisión")
        bucket = gcs_client().bucket(BUCKET)
        original = _load_original_manifest(bucket, sha)
        draft_blob = bucket.blob(f"staging/{sha}/review/draft.json")
        try:
            draft_blob.reload()
            current_generation = str(draft_blob.generation)
            current_wrapper = json.loads(draft_blob.download_as_text())
        except NotFound:
            current_generation = "0"
            current_wrapper = {"manifest": original, "revision": 0, "audit": []}
        if request.expected_generation != current_generation:
            raise HTTPException(status_code=409, detail="El borrador fue actualizado por otra sesión")

        run, candidate = _load_candidate_manifest(bucket, sha, request.etl_version, request.run_id)
        _schema_validate(candidate)
        now = datetime.now(timezone.utc).isoformat()
        previous_revision = int(current_wrapper.get("revision", 0))
        audit = list(current_wrapper.get("audit", []))
        audit.append({
            "revision": previous_revision + 1, "reviewer": reviewer, "updated_at": now,
            "note": request.note or "Candidato de reproceso seleccionado para revisión.",
            "action": "candidate_selected", "etl_version": request.etl_version,
            "run_id": request.run_id, "changes": [],
        })
        history_name = f"staging/{sha}/review/history/{now.replace(':', '-')}-{uuid.uuid4().hex}.json"
        bucket.blob(history_name).upload_from_string(
            json.dumps(current_wrapper, ensure_ascii=False), content_type="application/json", if_generation_match=0)
        new_wrapper = {
            "manifest": candidate, "revision": previous_revision + 1, "updated_at": now,
            "updated_by": reviewer, "note": request.note,
            "candidate_run": {"etl_version": request.etl_version, "run_id": request.run_id},
            "candidate_run_started_at": run.get("started_at"), "audit": audit,
        }
        expected_generation = 0 if current_generation == "0" else int(current_generation)
        try:
            draft_blob.upload_from_string(
                json.dumps(new_wrapper, ensure_ascii=False), content_type="application/json",
                if_generation_match=expected_generation,
            )
            draft_blob.reload()
        except PreconditionFailed as exc:
            raise HTTPException(status_code=409, detail="El borrador fue actualizado por otra sesión") from exc
        return {"sha256": sha, "draftGeneration": str(draft_blob.generation), "draftRevision": previous_revision + 1}
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except jsonschema.ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"El candidato no cumple el contrato: {exc.message}") from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible seleccionar el candidato: {type(exc).__name__}") from exc


@app.get("/ingestions/{sha}/runs/{etl_version}/{run_id}")
def get_candidate_run(sha: str, etl_version: str, run_id: str, _reviewer: str = Depends(_iap_identity)) -> dict[str, Any]:
    _validate_sha(sha)
    try:
        if _review_state(sha) != "REVIEW_REQUIRED":
            raise HTTPException(status_code=409, detail="El documento ya no está pendiente de revisión")
        run, manifest = _load_candidate_manifest(gcs_client().bucket(BUCKET), sha, etl_version, run_id)
        safe_run = {key: value for key, value in run.items() if not key.casefold().endswith("_uri")}
        return {"run": safe_run, "manifest": _browser_manifest(manifest)}
    except HTTPException:
        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible cargar el candidato: {type(exc).__name__}") from exc


@app.post("/ingestions/{sha}/approve")
def approve(sha: str, request: ApprovalRequest, reviewer: str = Depends(_iap_identity)) -> dict[str, Any]:
    try:
        return approve_gcs_manifest(
            sha, reviewer, request.note, expected_generation=request.expected_generation,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PreconditionFailed as exc:
        raise HTTPException(status_code=409, detail="El borrador cambió; recarga la revisión antes de aprobar") from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"No fue posible aprobar/publicar: {type(exc).__name__}") from exc
