"""Cloud Run ETL runtime for the ICID pilot.

Inputs and durable artifacts live in Cloud Storage. Neo4j publication only
happens through the authenticated approval endpoint after human review.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml
import jsonschema
from google import genai
from google.genai import types
from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage
from neo4j import GraphDatabase

from src.ardiga_ingest import (
    ETL_VERSION,
    MANIFEST_SCHEMA_VERSION,
    build_canonical_manifest,
    ensure_neo4j_schema,
    manifest_yaml,
    publish_manifest_neo4j,
    sha256_file,
)
from src.review_drafts import verify_review_support

REGION = os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1")
VERTEX_LOCATION = os.getenv("VERTEX_LOCATION", "global")
EMBEDDING_LOCATION = os.getenv("EMBEDDING_LOCATION", REGION)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
BUCKET = os.environ.get("ARDIGA_BUCKET", "")
NEO4J_URI = os.environ.get("NEO4J_URI", "")
NEO4J_USERNAME = os.environ.get("NEO4J_USERNAME", "neo4j")
NEO4J_PASSWORD = os.environ.get("NEO4J_PASSWORD", "")
TABLE_CONFIDENCE_MIN = float(os.getenv("TABLE_CONFIDENCE_MIN", "0.65"))

TABLE_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "valid": {"type": "BOOLEAN"},
        "table_type": {"type": "STRING"},
        "columns": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "text": {"type": "STRING"},
                    "header_path": {"type": "ARRAY", "items": {"type": "STRING"}},
                },
                "required": ["text", "header_path"],
            },
        },
        "rows": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "row_index": {"type": "INTEGER"},
                    "role": {"type": "STRING"},
                    "cells": {
                        "type": "ARRAY",
                        "items": {
                            "type": "OBJECT",
                            "properties": {
                                "row_index": {"type": "INTEGER"},
                                "column_index": {"type": "INTEGER"},
                                "text": {"type": "STRING"},
                                "row_span": {"type": "INTEGER"},
                                "col_span": {"type": "INTEGER"},
                                "role": {"type": "STRING"},
                                "confidence": {"type": "NUMBER"},
                            },
                            "required": ["row_index", "column_index", "text", "row_span", "col_span", "role"],
                        },
                    },
                },
                "required": ["row_index", "role", "cells"],
            },
        },
        "unreadable_cells": {"type": "ARRAY", "items": {"type": "STRING"}},
        "notes": {"type": "ARRAY", "items": {"type": "STRING"}},
    },
    "required": ["valid", "table_type", "columns", "rows", "unreadable_cells", "notes"],
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def gcs_client() -> storage.Client:
    return storage.Client()


def vertex_client(location: str | None = None) -> genai.Client:
    project = os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCP_PROJECT")
    if not project:
        raise RuntimeError("GOOGLE_CLOUD_PROJECT no está configurado")
    return genai.Client(vertexai=True, project=project, location=location or REGION)


def _json_object(text: str) -> dict[str, Any]:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.I | re.M)
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Vertex AI debe devolver un objeto JSON")
    return value


def _table_rows(table: Any) -> tuple[list[list[dict[str, Any]]], list[dict[str, Any]]]:
    raw_cells: list[dict[str, Any]] = []
    rows: list[list[dict[str, Any]]] = []
    for cell in table.data.table_cells:
        raw_cells.append({
            "text": cell.text,
            "row_index": cell.start_row_offset_idx,
            "column_index": cell.start_col_offset_idx,
            "row_span": cell.row_span or 1,
            "col_span": cell.col_span or 1,
            "column_header": bool(cell.column_header),
            "row_header": bool(cell.row_header),
            "bbox": list(cell.bbox.as_tuple()) if getattr(cell, "bbox", None) else None,
        })
    for row_index, row in enumerate(table.data.grid):
        rows.append([{
            "text": cell.text,
            "row_index": row_index,
            "column_index": column_index,
            "row_span": cell.row_span or 1,
            "col_span": cell.col_span or 1,
            "column_header": bool(cell.column_header),
            "row_header": bool(cell.row_header),
            "bbox": list(cell.bbox.as_tuple()) if getattr(cell, "bbox", None) else None,
        } for column_index, cell in enumerate(row)])
    return rows, raw_cells


def _table_anomalies(rows: list[list[dict[str, Any]]], raw_cells: list[dict[str, Any]], columns: list[str]) -> list[str]:
    reasons: list[str] = []
    if not rows or not raw_cells:
        reasons.append("empty_table")
    widths = {len(row) for row in rows if row}
    if len(widths) > 1:
        reasons.append("ragged_rows")
    if not columns or not any(str(value).strip() for value in columns):
        reasons.append("missing_headers")
    if rows and all(not any(str(cell.get("text") or "").strip() for cell in row) for row in rows):
        reasons.append("empty_text")
    return reasons


def _column_labels(columns: Any) -> list[str]:
    """Convert Docling/VLM header values into Neo4j-safe display labels."""
    if not isinstance(columns, list):
        return []
    labels: list[str] = []
    for column in columns:
        if isinstance(column, dict):
            label = column.get("text", "")
        else:
            label = column
        labels.append(str(label or ""))
    return labels


def _extract_table_with_vertex(client: genai.Client, image_path: Path, table: dict[str, Any]) -> dict[str, Any]:
    from PIL import Image

    prompt = (
        "Transcribe la tabla de la imagen usando la cuadrícula Docling solo como orientación. "
        "No inventes texto. Conserva filas/columnas, encabezados repetidos y spans. "
        "Representa cada columna como {text,header_path}; header_path conserva desde el encabezado agrupador hasta el encabezado final. "
        "Si una celda es ilegible usa texto vacío y agrega su coordenada 'fila,columna' a unreadable_cells. "
        "Devuelve JSON: {valid, table_type, columns:[{text,header_path}], rows:[{row_index,role,cells:["
        "{row_index,column_index,text,row_span,col_span,role,confidence}]}], unreadable_cells, notes}. "
        "Contexto del artículo: " + str(table.get("article_context") or "") + "\n"
        "Estructura Docling: " + json.dumps(table.get("docling_rows", []), ensure_ascii=False)
    )
    with Image.open(image_path) as source_image:
        image = source_image.convert("RGB")
        last_error: Exception | None = None
        for attempt in range(2):
            retry_prompt = prompt
            if last_error:
                retry_prompt += "\nLa respuesta previa no cumplió el formato. Devuelve JSON completo y respeta estrictamente el esquema; conserva todas las filas y celdas."
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=[retry_prompt, image],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=TABLE_RESPONSE_SCHEMA,
                    temperature=0,
                    max_output_tokens=12288,
                ),
            )
            try:
                return _json_object(response.text or "")
            except (json.JSONDecodeError, ValueError) as exc:
                last_error = exc
                if attempt == 1:
                    try:
                        from json_repair import repair_json

                        repaired = json.loads(repair_json(response.text or ""))
                        if not isinstance(repaired, dict):
                            raise ValueError("La respuesta reparada no es un objeto JSON")
                        repaired["_json_repaired"] = True
                        return repaired
                    except Exception as repair_exc:
                        last_error = ValueError(f"{exc}; JSON repair falló: {repair_exc}")
        excerpt = (response.text or "")[-500:].replace("\n", " ") if "response" in locals() else ""
        raise ValueError(f"Gemini no devolvió JSON válido tras dos intentos: {last_error}; respuesta_final={excerpt!r}")


def _normalize_vertex_rows(result: dict[str, Any], raw_cells: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    reasons: list[str] = []
    if result.get("_json_repaired"):
        reasons.append("vertex_json_repaired_requires_human_check")
    if result.get("valid") is not True:
        return [], ["vertex_invalid_table_result"]
    normalized_rows = []
    matched: set[int] = set()
    for row_position, row in enumerate(result.get("rows") or []):
        row_index = int(row.get("row_index", row_position)) if isinstance(row, dict) else row_position
        role = row.get("role", "data") if isinstance(row, dict) else "data"
        cells = row.get("cells", []) if isinstance(row, dict) else row
        normalized_cells = []
        for column_position, cell in enumerate(cells):
            if not isinstance(cell, dict):
                cell = {"text": cell}
            ri = int(cell.get("row_index", row_index))
            ci = int(cell.get("column_index", column_position))
            rs = max(1, int(cell.get("row_span") or 1))
            cs = max(1, int(cell.get("col_span") or 1))
            matches = []
            for source_index, source in enumerate(raw_cells):
                source_row = int(source.get("row_index", 0))
                source_col = int(source.get("column_index", 0))
                source_rs = max(1, int(source.get("row_span") or 1))
                source_cs = max(1, int(source.get("col_span") or 1))
                if source_row < ri + rs and ri < source_row + source_rs and source_col < ci + cs and ci < source_col + source_cs:
                    matches.append(source_index)
                    matched.add(source_index)
            confidence = cell.get("confidence")
            if confidence is not None:
                confidence = float(confidence)
                if confidence < TABLE_CONFIDENCE_MIN:
                    reasons.append(f"low_confidence:{ri}:{ci}")
            if cell.get("text") is None or not str(cell.get("text") or "").strip():
                reasons.append(f"unreadable_cell:{ri}:{ci}")
            if not matches:
                reasons.append(f"unmatched_cell:{ri}:{ci}")
            matched_boxes = [raw_cells[index].get("bbox") for index in matches if raw_cells[index].get("bbox")]
            bbox = None
            if len(matched_boxes) == 1:
                bbox = matched_boxes[0]
            elif matched_boxes and all(len(box) == 4 for box in matched_boxes):
                bbox = [min(box[0] for box in matched_boxes), min(box[1] for box in matched_boxes),
                        max(box[2] for box in matched_boxes), max(box[3] for box in matched_boxes)]
            normalized_cells.append({
                "text": cell.get("text"), "row_index": ri, "column_index": ci,
                "row_span": rs, "col_span": cs,
                "column_header": cell.get("role") in {"header", "column_header", "repeated_header"},
                "row_header": cell.get("role") == "row_header", "role": cell.get("role", "data"),
                "confidence": confidence, "bbox": bbox, "docling_cell_indices": matches,
            })
        normalized_rows.append({"row_index": row_index, "role": role, "cells": normalized_cells})
    if not normalized_rows:
        reasons.append("vertex_returned_no_rows")
    if len(matched) < len(raw_cells):
        reasons.append(f"unmapped_docling_cells:{len(raw_cells) - len(matched)}")
    if result.get("unreadable_cells"):
        reasons.append("vertex_unreadable_cells")
    return normalized_rows, list(dict.fromkeys(reasons))


def _reconstruct_anomalous_tables(
    bucket: storage.Bucket,
    base_prefix: str,
    extraction: dict[str, Any],
    work_dir: Path,
    client: genai.Client,
) -> dict[str, int]:
    """Retry anomalous tables using persisted crops without rerunning PDF OCR."""
    reconstructed = 0
    failed = 0
    skipped = 0
    for table in extraction.get("tables", []):
        if not isinstance(table, dict):
            continue
        reasons = list(table.get("review_reasons") or [])
        should_retry = bool(table.get("review_required")) or any(
            reason in {"empty_text", "missing_headers", "vertex_vlm_failed"} for reason in reasons
        )
        if not should_retry:
            skipped += 1
            continue
        crop_uri = str(table.get("crop_uri") or "")
        bucket_prefix = f"gs://{bucket.name}/"
        crop_name = crop_uri[len(bucket_prefix):] if crop_uri.startswith(bucket_prefix) else ""
        if not crop_name:
            crop_name = f"{base_prefix}/table_crops/table_{int(table.get('table_index', 0)):04d}.png"
            crop_uri = f"gs://{bucket.name}/{crop_name}"
        crop_blob = bucket.blob(crop_name)
        if not crop_blob.exists():
            table["review_reasons"] = list(dict.fromkeys([*reasons, "table_crop_unavailable"]))
            table["review_required"] = True
            failed += 1
            continue
        crop_path = work_dir / f"repair_table_{int(table.get('table_index', 0)):04d}.png"
        crop_blob.download_to_filename(str(crop_path))
        try:
            result = _extract_table_with_vertex(client, crop_path, {
                "docling_rows": table.get("docling_rows", []),
                "article_context": table.get("article_context", ""),
            })
            normalized_rows, vertex_reasons = _normalize_vertex_rows(result, table.get("raw_cells", []))
            if not normalized_rows:
                raise ValueError("Gemini no devolvió filas estructuradas")
            table["rows"] = normalized_rows
            table["columns"] = _column_labels(result.get("columns") or table.get("columns"))
            table["column_header_paths"] = [
                [str(part) for part in item.get("header_path", []) if str(part).strip()]
                if isinstance(item, dict) and isinstance(item.get("header_path"), list)
                else [str(item.get("text") or "") if isinstance(item, dict) else str(item or "")]
                for item in (result.get("columns") or table.get("columns") or [])
            ]
            retained = [reason for reason in reasons if reason not in {"empty_text", "missing_headers", "vertex_vlm_failed"}]
            table["review_reasons"] = list(dict.fromkeys([
                *retained, *vertex_reasons, "vertex_vlm_reconstructed_requires_human_check",
            ]))
            table["source"] = "docling+vertex_vlm"
            table["qwen_extraction"] = result
            table["extraction_model"] = GEMINI_MODEL
            table["crop_uri"] = crop_uri
            table.pop("crop_path", None)
            table["review_required"] = True
            reconstructed += 1
        except Exception as exc:
            table["qwen_extraction"] = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}
            table["review_reasons"] = list(dict.fromkeys([*reasons, "vertex_vlm_failed"]))
            table["review_required"] = True
            failed += 1
    return {"reconstructed": reconstructed, "failed": failed, "skipped": skipped}


def extract_document(pdf_path: Path, work_dir: Path, client: genai.Client) -> dict[str, Any]:
    """Run Docling in CPU mode and route only structurally anomalous tables to Gemini."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, RapidOcrOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    options = PdfPipelineOptions()
    options.do_ocr = True
    options.ocr_options = RapidOcrOptions(force_full_page_ocr=True)
    options.images_scale = 2.0
    options.generate_page_images = True
    options.generate_table_images = True
    options.do_table_structure = True
    options.table_structure_options.mode = TableFormerMode.ACCURATE
    options.table_structure_options.do_cell_matching = False
    converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
    document = converter.convert(str(pdf_path)).document

    blocks: list[dict[str, Any]] = []
    page_numbers: set[int] = set()
    active_article: str | None = None
    for ordinal, (item, _level) in enumerate(document.iterate_items()):
        label = getattr(getattr(item, "label", None), "name", "other")
        text = str(getattr(item, "text", "") or "")
        prov = item.prov[0] if getattr(item, "prov", None) else None
        page = int(prov.page_no) if prov else None
        bbox = list(prov.bbox.as_tuple()) if prov and getattr(prov, "bbox", None) else None
        if page:
            page_numbers.add(page)
        match = re.match(r"^\s*(?:ART[IÍ]CULO|ART\.)\s*(Único|[0-9]+[A-Za-z]?)", text, re.I)
        if match:
            active_article = match.group(1)
        if text.strip():
            blocks.append({
                "ordinal": ordinal,
                "kind": "heading" if "HEADER" in label or "TITLE" in label else "paragraph",
                "label": label, "text": text, "page": page, "bbox": bbox,
                "article_number": active_article,
            })

    crops = work_dir / "table_crops"
    crops.mkdir(parents=True, exist_ok=True)
    tables: list[dict[str, Any]] = []
    for index, table_obj in enumerate(document.tables):
        prov = table_obj.prov[0] if getattr(table_obj, "prov", None) else None
        page = int(prov.page_no) if prov else None
        bbox = list(prov.bbox.as_tuple()) if prov and getattr(prov, "bbox", None) else None
        rows, raw_cells = _table_rows(table_obj)
        columns = [str(cell.get("text") or "") for cell in (rows[0] if rows else [])]
        kind_text = " ".join(str(cell.get("text") or "") for row in rows for cell in row).casefold()
        table_type = "equivalence" if any(x in kind_text for x in ("homologación", "convalidación", "equivalente")) else "curriculum_grid" if any(x in kind_text for x in ("asignatura", "créditos", "semestre")) else "unknown"
        context = " ".join(block["text"] for block in blocks[-8:] if page is None or block.get("page") == page)
        crop_path = crops / f"table_{index:04d}.png"
        crop_ok = False
        try:
            image = table_obj.get_image(document)
            if image is not None:
                image.save(crop_path, format="PNG")
                crop_ok = True
        except Exception:
            crop_ok = False

        anomaly_reasons = _table_anomalies(rows, raw_cells, columns)
        qwen_output: dict[str, Any] = {}
        final_rows = rows
        review_reasons = list(anomaly_reasons)
        source = "docling"
        if anomaly_reasons:
            if not crop_ok:
                review_reasons.append("table_crop_unavailable")
            else:
                try:
                    qwen_output = _extract_table_with_vertex(client, crop_path, {
                        "docling_rows": rows, "article_context": context,
                    })
                    final_rows, vertex_reasons = _normalize_vertex_rows(qwen_output, raw_cells)
                    review_reasons.extend(vertex_reasons)
                    if final_rows:
                        source = "docling+vertex_vlm"
                        if any(str(cell.get("text") or "").strip() for row in final_rows for cell in row.get("cells", [])):
                            review_reasons = [reason for reason in review_reasons if reason != "empty_text"]
                        if any(str(column).strip() for column in _column_labels(qwen_output.get("columns"))):
                            review_reasons = [reason for reason in review_reasons if reason != "missing_headers"]
                        review_reasons.append("vertex_vlm_reconstructed_requires_human_check")
                except Exception as exc:
                    qwen_output = {"valid": False, "error": f"{type(exc).__name__}: {exc}"}
                    review_reasons.append("vertex_vlm_failed")
        structured_columns = qwen_output.get("columns") or columns
        header_paths = []
        for column in structured_columns if isinstance(structured_columns, list) else []:
            if isinstance(column, dict):
                path = column.get("header_path")
                header_paths.append([str(part) for part in path if str(part).strip()] if isinstance(path, list) else [str(column.get("text") or "")])
            else:
                header_paths.append([str(column or "")])
        tables.append({
            "table_index": index, "table_type": table_type, "page": page, "bbox": bbox,
            "columns": _column_labels(structured_columns), "column_header_paths": header_paths,
            "rows": final_rows,
            "docling_rows": rows, "raw_cells": raw_cells,
            "crop_path": str(crop_path) if crop_ok else None,
            "article_number": next((b.get("article_number") for b in reversed(blocks) if b.get("page") == page), None),
            "article_context": context, "source": source,
            "qwen_extraction": qwen_output, "extraction_model": GEMINI_MODEL,
            "review_required": bool(review_reasons),
            "review_reasons": list(dict.fromkeys(review_reasons)),
        })

    try:
        full_text = document.export_to_markdown()
    except Exception:
        full_text = "\n\n".join(block["text"] for block in blocks)
    page_count = len(getattr(document, "pages", {}))
    all_pages = set(range(1, page_count + 1)) if page_count else page_numbers
    return {
        "docling_version": getattr(__import__("docling"), "__version__", None),
        "page_count": page_count, "pages": sorted(page_numbers),
        "pages_without_extracted_items": sorted(all_pages - page_numbers),
        "full_text": full_text, "blocks": blocks, "tables": tables,
    }


def extract_metadata(client: genai.Client, extraction: dict[str, Any]) -> dict[str, Any]:
    evidence = {
        "full_text": str(extraction.get("full_text", ""))[:80000],
        "blocks": [{key: block.get(key) for key in ("page", "article_number", "text", "bbox")} for block in extraction.get("blocks", [])],
        "tables": [{key: table.get(key) for key in ("table_index", "table_type", "page", "article_number", "columns", "rows")} for table in extraction.get("tables", [])],
    }
    prompt = (
        "Extrae metadatos explícitos de este decreto universitario. No infieras datos ausentes. "
        "Devuelve JSON {metadata:{resolution_number_raw,issue_date,legal_valid_from,legal_valid_to,"
        "career_id,career_name,plan_id,plan_name,act_type,applies_to_cohorts,amends,repeals,supersedes,title},"
        "evidence:{campo:{quote,page,bbox,confidence}},assertions:[{subject,predicate,object,value,valid_from,valid_to,"
        "date_precision,confidence,evidence:{quote,page,bbox}}],metadata_conflicts:[]}. "
        "Cada campo no nulo debe tener cita literal y página. Diferencia fecha de emisión y vigencia. "
        "Las relaciones normativas deben venir de disposiciones operativas, no de vistos o referencias.\n"
        "Extrae afirmaciones explícitas con predicados solo de AMENDS, REPEALS, SUPERSEDES, ESTABLISHES, "
        "APPLIES_TO, HAS_COURSE, REQUIRES, EQUIVALENT_TO y HAS_EGRESS_RULE. Si no hay una afirmación clara, devuelve []. "
        "Cada afirmación debe incluir evidencia literal, página y bbox si existe. No infieras vigencias.\n"
        + json.dumps(evidence, ensure_ascii=False)
    )
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json", temperature=0, max_output_tokens=8192,
        ),
    )
    result = _json_object(response.text or "")
    result["model"] = GEMINI_MODEL
    return result


def _upload_file(client: storage.Client, bucket: str, local_path: Path, object_name: str, content_type: str | None = None) -> str:
    blob = client.bucket(bucket).blob(object_name)
    try:
        # Staging objects are immutable per document hash and ETL version. A
        # retry after a partial run must not need delete permission to replace
        # an artifact that was already uploaded successfully.
        blob.upload_from_filename(
            str(local_path), content_type=content_type, if_generation_match=0,
        )
    except PreconditionFailed:
        # Generation 0 means "create only". If the object already exists, a
        # previous attempt (or concurrent duplicate event) wrote it first.
        pass
    return f"gs://{bucket}/{object_name}"


def _set_ingestion_status(driver: Any, sha: str, status: str, **properties: Any) -> None:
    with driver.session() as session:
        session.run(
            "MERGE (i:IngestionRecord {sha256:$sha}) SET i.status=$status, i.updatedAt=datetime($now), i += $props",
            sha=sha, status=status, now=utc_now(), props=properties,
        ).consume()


def run_ingestion_job() -> dict[str, Any]:
    """Cloud Run Job entry point. Requires GCS_OBJECT and ARDIGA_BUCKET."""
    object_name = os.environ.get("GCS_OBJECT", "")
    if not BUCKET or not object_name:
        raise RuntimeError("ARDIGA_BUCKET y GCS_OBJECT son obligatorios")
    if not object_name.startswith("incoming/ICID/") or not object_name.casefold().endswith(".pdf"):
        raise ValueError("La ingesta solo acepta PDFs de incoming/ICID/")
    if not NEO4J_URI or not NEO4J_PASSWORD:
        raise RuntimeError("NEO4J_URI y NEO4J_PASSWORD son obligatorios")

    gcs = gcs_client()
    bucket = gcs.bucket(BUCKET)
    source_generation = os.getenv("GCS_GENERATION")
    source_blob = bucket.blob(object_name, generation=int(source_generation)) if source_generation else bucket.blob(object_name)
    with tempfile.TemporaryDirectory(prefix="ardiga-icid-") as tmp:
        work_dir = Path(tmp)
        pdf_path = work_dir / Path(object_name).name
        source_blob.download_to_filename(str(pdf_path))
        sha = sha256_file(pdf_path)
        prefix = f"staging/{sha}"
        driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))
        try:
            ensure_neo4j_schema(driver)
            with driver.session() as session:
                record = session.run("MATCH (i:IngestionRecord {sha256:$sha}) RETURN i.status AS status", sha=sha).single()
            if record and record["status"] == "PUBLISHED":
                return {"sha256": sha, "status": "SKIPPED_PUBLISHED"}
            if record and record["status"] == "REVIEW_REQUIRED":
                return {"sha256": sha, "status": "REVIEW_REQUIRED"}
            _set_ingestion_status(driver, sha, "EXTRACTING", stage="docling", sourceUri=f"gs://{BUCKET}/{object_name}", filename=pdf_path.name)
            client = vertex_client(VERTEX_LOCATION)
            checkpoint_prefix = f"{prefix}/checkpoints/{ETL_VERSION}"
            extraction_checkpoint = bucket.blob(f"{checkpoint_prefix}/extraction.json")
            if extraction_checkpoint.exists():
                extraction = json.loads(extraction_checkpoint.download_as_text())
            else:
                extraction = extract_document(pdf_path, work_dir, client)
                for crop in (work_dir / "table_crops").glob("*.png") if (work_dir / "table_crops").exists() else []:
                    crop_uri = _upload_file(gcs, BUCKET, crop, f"{prefix}/table_crops/{crop.name}", "image/png")
                    table_index = int(crop.stem.split("_")[-1])
                    for table in extraction.get("tables", []):
                        if table.get("table_index") == table_index:
                            table["crop_uri"] = crop_uri
                            table.pop("crop_path", None)
                extraction_checkpoint.upload_from_string(json.dumps(extraction, ensure_ascii=False), content_type="application/json")

            _set_ingestion_status(driver, sha, "EXTRACTING", stage="metadata", sourceUri=f"gs://{BUCKET}/{object_name}", filename=pdf_path.name)
            metadata_checkpoint = bucket.blob(f"{checkpoint_prefix}/metadata_candidate.json")
            if metadata_checkpoint.exists():
                candidate = json.loads(metadata_checkpoint.download_as_text())
            else:
                try:
                    candidate = extract_metadata(client, extraction)
                except ValueError as exc:
                    candidate = {
                        "metadata": {}, "evidence": {}, "assertions": [],
                        "metadata_conflicts": [f"Vertex AI devolvió metadatos no válidos: {exc}"],
                        "model": GEMINI_MODEL,
                    }
                metadata_checkpoint.upload_from_string(json.dumps(candidate, ensure_ascii=False), content_type="application/json")
            manifest, reasons = build_canonical_manifest(candidate, extraction, pdf_path, sha)
            table_reviews = [
                {"table_index": table.get("table_index"), "page": table.get("page"), "table_type": table.get("table_type"), "reason": table.get("review_reasons", [])}
                for table in extraction.get("tables", []) if table.get("review_required")
            ]
            # The ICID pilot always requires a human sign-off before graph publication.
            review_reasons = list(dict.fromkeys([*reasons, "Aprobación humana obligatoria para el piloto ICID."]))
            manifest["review"] = {"required": True, "reasons": review_reasons, "table_review_pending": table_reviews}
            manifest["source"]["source_uri"] = f"gs://{BUCKET}/{object_name}"
            manifest["extraction"].update({"model": GEMINI_MODEL, "etl_version": ETL_VERSION, "created_at": utc_now()})

            _set_ingestion_status(driver, sha, "EXTRACTING", stage="validate_and_stage", sourceUri=f"gs://{BUCKET}/{object_name}", filename=pdf_path.name)
            extraction_path = work_dir / "extraction.json"
            extraction_path.write_text(json.dumps(extraction, ensure_ascii=False, indent=2), encoding="utf-8")
            full_text_path = work_dir / "full_text.md"
            full_text_path.write_text(str(extraction.get("full_text") or ""), encoding="utf-8")
            validation_path = work_dir / "validation.json"
            validation_path.write_text(json.dumps({"reasons": review_reasons, "table_review_pending": table_reviews}, ensure_ascii=False, indent=2), encoding="utf-8")
            validation_uri = _upload_file(gcs, BUCKET, validation_path, f"{prefix}/validation.json", "application/json")
            source_archive = bucket.blob(f"archive/{sha}/source.pdf")
            if not source_archive.exists():
                bucket.copy_blob(source_blob, bucket, new_name=source_archive.name)
            extraction_uri = _upload_file(gcs, BUCKET, extraction_path, f"{prefix}/extraction.json", "application/json")
            full_text_uri = _upload_file(gcs, BUCKET, full_text_path, f"{prefix}/full_text.md", "text/markdown")
            schema_path = Path(__file__).resolve().parent.parent / "schemas" / "manifest.schema.json"
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            jsonschema.validate(manifest, schema)
            manifest_path = work_dir / "manifest.yaml"
            manifest_path.write_text(manifest_yaml(manifest), encoding="utf-8")
            manifest_uri = _upload_file(gcs, BUCKET, manifest_path, f"{prefix}/manifest.yaml", "application/yaml")
            _set_ingestion_status(
                driver, sha, "REVIEW_REQUIRED", documentId=manifest["document_id"],
                sourceUri=f"gs://{BUCKET}/{object_name}", extractionUri=extraction_uri,
                fullTextUri=full_text_uri,
                manifestUri=manifest_uri, validationUri=validation_uri,
                reviewReasonsJson=json.dumps(review_reasons, ensure_ascii=False),
                tableReviewCount=len(table_reviews), etlVersion=ETL_VERSION,
            )
            return {"sha256": sha, "status": "REVIEW_REQUIRED", "manifest_uri": manifest_uri, "reasons": review_reasons}
        except Exception as exc:
            if locals().get("sha"):
                _set_ingestion_status(driver, sha, "FAILED", lastError=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            driver.close()


def run_reprocess_job() -> dict[str, Any]:
    """Create an immutable extraction candidate without changing review/publication state."""
    sha = os.getenv("REPROCESS_SHA", "").lower()
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("REPROCESS_SHA debe ser un SHA-256 hexadecimal")
    if not BUCKET:
        raise RuntimeError("ARDIGA_BUCKET es obligatorio")
    run_id = os.getenv("REPROCESS_RUN_ID", "") or uuid.uuid4().hex
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", run_id):
        raise ValueError("REPROCESS_RUN_ID solo admite letras, números, punto, guion y guion bajo")
    base_prefix = os.getenv("REPROCESS_BASE_PREFIX", "").strip("/")
    base_parts = base_prefix.split("/") if base_prefix else []
    if base_prefix and (
        base_parts[:2] != ["staging", sha] or any(part in {".", ".."} for part in base_parts)
    ):
        raise ValueError("REPROCESS_BASE_PREFIX debe permanecer dentro del staging del mismo SHA")

    gcs = gcs_client()
    bucket = gcs.bucket(BUCKET)
    prefix = f"staging/{sha}/runs/{ETL_VERSION}/{run_id}"
    run_blob = bucket.blob(f"{prefix}/run.json")
    if run_blob.exists():
        prior = json.loads(run_blob.download_as_text())
        if prior.get("status") == "COMPLETE":
            return {"sha256": sha, "run_id": run_id, "status": "ALREADY_COMPLETE", "prefix": prefix}
        run_blob.reload()
        prior.update({"status": "RUNNING", "restarted_at": utc_now()})
        prior.pop("last_error", None)
        run_blob.upload_from_string(json.dumps(prior, ensure_ascii=False), content_type="application/json",
                                    if_generation_match=int(run_blob.generation))
    else:
        try:
            run_blob.upload_from_string(
                json.dumps({"sha256": sha, "run_id": run_id, "etl_version": ETL_VERSION,
                            "status": "RUNNING", "started_at": utc_now()}, ensure_ascii=False),
                content_type="application/json", if_generation_match=0,
            )
        except PreconditionFailed:
            prior = json.loads(run_blob.download_as_text())
            if prior.get("status") == "COMPLETE":
                return {"sha256": sha, "run_id": run_id, "status": "ALREADY_COMPLETE", "prefix": prefix}

    source_blob = bucket.blob(f"archive/{sha}/source.pdf")
    if not source_blob.exists():
        raise FileNotFoundError(f"No existe la copia archivada archive/{sha}/source.pdf")
    original_manifest_blob = bucket.blob(f"staging/{sha}/manifest.yaml")
    if not original_manifest_blob.exists():
        raise FileNotFoundError(f"No existe el manifiesto original staging/{sha}/manifest.yaml")
    original_manifest = yaml.safe_load(original_manifest_blob.download_as_text())
    base_manifest = original_manifest
    base_extraction_blob = None
    if base_prefix:
        base_manifest_blob = bucket.blob(f"{base_prefix}/manifest.yaml")
        base_extraction_blob = bucket.blob(f"{base_prefix}/extraction.json")
        if not base_manifest_blob.exists() or not base_extraction_blob.exists():
            raise FileNotFoundError("El prefijo base debe contener manifest.yaml y extraction.json")
        base_manifest = yaml.safe_load(base_manifest_blob.download_as_text())
    original_filename = Path(str(original_manifest.get("source", {}).get("filename") or f"{sha}.pdf")).name
    if not original_filename.casefold().endswith(".pdf"):
        original_filename = f"{sha}.pdf"
    with tempfile.TemporaryDirectory(prefix="ardiga-reprocess-") as tmp:
        work_dir = Path(tmp)
        pdf_path = work_dir / original_filename
        source_blob.download_to_filename(str(pdf_path))
        actual_sha = sha256_file(pdf_path)
        if actual_sha != sha:
            raise ValueError("El SHA-256 del PDF archivado no coincide con REPROCESS_SHA")
        client = vertex_client(VERTEX_LOCATION)
        extraction_checkpoint = bucket.blob(f"{prefix}/checkpoints/extraction.json")
        reconstruction_metrics = {"reconstructed": 0, "failed": 0, "skipped": 0}
        if extraction_checkpoint.exists():
            extraction = json.loads(extraction_checkpoint.download_as_text())
        elif base_extraction_blob is not None:
            extraction = json.loads(base_extraction_blob.download_as_text())
            reconstruction_metrics = _reconstruct_anomalous_tables(
                bucket, base_prefix, extraction, work_dir, client,
            )
            extraction["etl_version"] = ETL_VERSION
            extraction["run_id"] = run_id
            extraction["source_sha256"] = sha
            extraction["candidate_created_at"] = utc_now()
            extraction_checkpoint.upload_from_string(
                json.dumps(extraction, ensure_ascii=False), content_type="application/json")
        else:
            extraction = extract_document(pdf_path, work_dir, client)
            for crop in (work_dir / "table_crops").glob("*.png") if (work_dir / "table_crops").exists() else []:
                table_index = int(crop.stem.split("_")[-1])
                crop_uri = _upload_file(gcs, BUCKET, crop, f"{prefix}/table_crops/{crop.name}", "image/png")
                for table in extraction.get("tables", []):
                    if table.get("table_index") == table_index:
                        table["crop_uri"] = crop_uri
                        table.pop("crop_path", None)
                        break
            extraction["etl_version"] = ETL_VERSION
            extraction["run_id"] = run_id
            extraction["source_sha256"] = sha
            extraction["candidate_created_at"] = utc_now()
            extraction_checkpoint.upload_from_string(
                json.dumps(extraction, ensure_ascii=False), content_type="application/json")

        metadata_checkpoint = bucket.blob(f"{prefix}/checkpoints/metadata.json")
        if metadata_checkpoint.exists():
            candidate = json.loads(metadata_checkpoint.download_as_text())
        elif base_prefix:
            candidate = {
                "metadata": base_manifest.get("metadata", {}),
                "evidence": base_manifest.get("evidence", {}),
                "assertions": base_manifest.get("assertions", []),
                "metadata_conflicts": [],
                "model": base_manifest.get("extraction", {}).get("model"),
            }
            metadata_checkpoint.upload_from_string(json.dumps(candidate, ensure_ascii=False), content_type="application/json")
        else:
            try:
                candidate = extract_metadata(client, extraction)
            except Exception as exc:
                candidate = {
                    "metadata": {}, "evidence": {}, "assertions": [],
                    "metadata_conflicts": [f"No fue posible extraer metadatos: {type(exc).__name__}: {exc}"],
                    "model": GEMINI_MODEL,
                }
            metadata_checkpoint.upload_from_string(json.dumps(candidate, ensure_ascii=False), content_type="application/json")
        manifest, reasons = build_canonical_manifest(candidate, extraction, pdf_path, sha)
        table_reviews = [
            {"table_index": table.get("table_index"), "page": table.get("page"),
             "table_type": table.get("table_type"), "reason": table.get("review_reasons", [])}
            for table in extraction.get("tables", []) if table.get("review_required")
        ]
        review_reasons = list(dict.fromkeys([*reasons, "Candidato de reproceso; aprobación humana obligatoria."]))
        manifest["review"] = {"required": True, "reasons": review_reasons, "table_review_pending": table_reviews}
        manifest["source"]["source_uri"] = f"gs://{BUCKET}/archive/{sha}/source.pdf"
        manifest["extraction"].update({"model": GEMINI_MODEL, "etl_version": ETL_VERSION, "created_at": utc_now()})
        manifest["extraction"]["run_id"] = run_id

        schema_path = Path(__file__).resolve().parent.parent / "schemas" / "manifest.schema.json"
        jsonschema.validate(manifest, json.loads(schema_path.read_text(encoding="utf-8")))
        extraction_uri = f"gs://{BUCKET}/{prefix}/extraction.json"
        validation_uri = f"gs://{BUCKET}/{prefix}/validation.json"
        manifest_uri = f"gs://{BUCKET}/{prefix}/manifest.yaml"
        bucket.blob(f"{prefix}/extraction.json").upload_from_string(
            json.dumps(extraction, ensure_ascii=False, indent=2), content_type="application/json")
        bucket.blob(f"{prefix}/validation.json").upload_from_string(
            json.dumps({"reasons": review_reasons, "table_review_pending": table_reviews}, ensure_ascii=False, indent=2),
            content_type="application/json")
        bucket.blob(f"{prefix}/full_text.md").upload_from_string(
            str(extraction.get("full_text") or ""), content_type="text/markdown")
        bucket.blob(f"{prefix}/manifest.yaml").upload_from_string(
            manifest_yaml(manifest), content_type="application/yaml")
        for index, table in enumerate(extraction.get("tables", [])):
            table_payload = {
                "table_index": index, "source_engine": table.get("source"),
                "model": table.get("extraction_model"), "columns": table.get("columns"),
                "rows": table.get("rows"), "raw_cells": table.get("raw_cells"),
                "review_required": table.get("review_required"),
                "review_reasons": table.get("review_reasons"),
            }
            bucket.blob(f"{prefix}/tables/{index:04d}.json").upload_from_string(
                json.dumps(table_payload, ensure_ascii=False, indent=2), content_type="application/json")
        final = {
            "sha256": sha, "run_id": run_id, "etl_version": ETL_VERSION,
            "status": "COMPLETE", "started_at": json.loads(run_blob.download_as_text()).get("started_at"),
            "completed_at": utc_now(), "manifest_uri": manifest_uri,
            "extraction_uri": extraction_uri, "validation_uri": validation_uri,
            "table_count": len(extraction.get("tables", [])),
            "tables_requiring_review": len(table_reviews), "reasons": review_reasons,
            "table_reconstruction": reconstruction_metrics,
        }
        run_blob.upload_from_string(json.dumps(final, ensure_ascii=False, indent=2), content_type="application/json")
        return final


def mark_reprocess_failed(error: Exception) -> None:
    sha = os.getenv("REPROCESS_SHA", "").lower()
    run_id = os.getenv("REPROCESS_RUN_ID", "")
    if not BUCKET or not re.fullmatch(r"[a-f0-9]{64}", sha) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", run_id):
        return
    blob = gcs_client().bucket(BUCKET).blob(f"staging/{sha}/runs/{ETL_VERSION}/{run_id}/run.json")
    if not blob.exists():
        return
    try:
        record = json.loads(blob.download_as_text())
        if record.get("status") == "COMPLETE":
            return
        blob.reload()
        record.update({"status": "FAILED", "last_error": f"{type(error).__name__}: {error}", "updated_at": utc_now()})
        blob.upload_from_string(json.dumps(record, ensure_ascii=False, indent=2), content_type="application/json",
                                 if_generation_match=int(blob.generation))
    except Exception:
        # Preserve the primary Cloud Run failure; execution logs remain authoritative.
        return


def approve_gcs_manifest(sha: str, reviewer: str, note: str = "", expected_generation: str = "0") -> dict[str, Any]:
    """Approve the latest audited draft, retaining the original extraction unchanged."""
    if not re.fullmatch(r"[a-f0-9]{64}", sha):
        raise ValueError("sha debe ser un SHA-256 hexadecimal")
    if not reviewer.strip():
        raise ValueError("reviewer es obligatorio")
    if not NEO4J_URI or not NEO4J_PASSWORD:
        raise RuntimeError("Neo4j no está configurado")
    gcs = gcs_client()
    bucket = gcs.bucket(BUCKET)
    staged_blob = bucket.blob(f"staging/{sha}/manifest.yaml")
    if not staged_blob.exists():
        raise FileNotFoundError(f"No existe manifiesto staged para {sha}")
    original_manifest = yaml.safe_load(staged_blob.download_as_text())
    if original_manifest.get("document_version_id") != sha:
        raise ValueError("El manifiesto no coincide con el SHA de la versión")
    draft_blob = bucket.blob(f"staging/{sha}/review/draft.json")
    try:
        draft_blob.reload()
        current_generation = str(draft_blob.generation)
        wrapper = json.loads(draft_blob.download_as_text())
    except Exception as exc:
        from google.cloud.exceptions import NotFound
        if not isinstance(exc, NotFound):
            raise
        current_generation, wrapper = "0", {"manifest": original_manifest, "revision": 0, "audit": []}
    if str(expected_generation) != current_generation:
        raise PreconditionFailed("El borrador cambió; recarga la revisión antes de aprobar")
    manifest = wrapper.get("manifest")
    if not isinstance(manifest, dict) or manifest.get("document_version_id") != sha:
        raise ValueError("El borrador no coincide con la versión de origen")
    candidate_run = wrapper.get("candidate_run")
    evidence_manifest = original_manifest
    selected_extraction_uri = f"gs://{BUCKET}/staging/{sha}/extraction.json"
    selected_full_text_uri = f"gs://{BUCKET}/staging/{sha}/full_text.md"
    if candidate_run:
        etl_version = str(candidate_run.get("etl_version", ""))
        run_id = str(candidate_run.get("run_id", ""))
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", etl_version) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", run_id):
            raise ValueError("La ejecución seleccionada no es válida")
        candidate_prefix = f"staging/{sha}/runs/{etl_version}/{run_id}"
        candidate_run_blob = bucket.blob(f"{candidate_prefix}/run.json")
        candidate_manifest_blob = bucket.blob(f"{candidate_prefix}/manifest.yaml")
        if not candidate_run_blob.exists() or not candidate_manifest_blob.exists():
            raise FileNotFoundError("No se encuentran los artefactos de la ejecución seleccionada")
        candidate_record = json.loads(candidate_run_blob.download_as_text())
        if candidate_record.get("status") != "COMPLETE" or candidate_record.get("sha256") != sha:
            raise ValueError("La ejecución seleccionada no está completa para este documento")
        evidence_manifest = yaml.safe_load(candidate_manifest_blob.download_as_text())
        if not isinstance(evidence_manifest, dict) or evidence_manifest.get("document_version_id") != sha:
            raise ValueError("La evidencia de la ejecución seleccionada no coincide con el documento")
        selected_extraction_uri = f"gs://{BUCKET}/{candidate_prefix}/extraction.json"
        selected_full_text_uri = f"gs://{BUCKET}/{candidate_prefix}/full_text.md"
    audit = wrapper.get("audit", [])
    manual_overrides = verify_review_support(evidence_manifest, manifest, audit, approval_note=note)
    with GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD)) as driver:
        with driver.session() as session:
            state = session.run("MATCH (i:IngestionRecord {sha256:$sha}) RETURN i.status AS status", sha=sha).single()
        if state and state["status"] == "PUBLISHED":
            approved_uri = f"gs://{BUCKET}/approved/{sha}/manifest.yaml"
            return {"sha256": sha, "status": "PUBLISHED", "manifest_uri": approved_uri, "idempotent": True}
        if not state or state["status"] not in {"REVIEW_REQUIRED", "APPROVED"}:
            raise ValueError("La versión no está pendiente de revisión")
        # Preserve the first approval record on a retry after a failed Neo4j commit.
        manifest["review"] = {
            **manifest.get("review", {}), "required": False,
            "reasons": manifest.get("review", {}).get("reasons", []),
            "human_review": {"reviewer": reviewer, "note": note, "reviewed_at": utc_now(),
                             "draft_revision": int(wrapper.get("revision", 0)),
                             "draft_generation": current_generation,
                             "candidate_run": candidate_run,
                             "manual_overrides": manual_overrides},
        }
        schema_path = Path(__file__).resolve().parent.parent / "schemas" / "manifest.schema.json"
        jsonschema.validate(manifest, json.loads(schema_path.read_text(encoding="utf-8")))
        archive_prefix = f"approved/{sha}"
        approved_blob = bucket.blob(f"{archive_prefix}/manifest.yaml")
        serialized_manifest = manifest_yaml(manifest)
        approved_blob.upload_from_string(serialized_manifest, content_type="application/yaml")
        # Keep the exact approved manifest and the evidence used to review it together.
        archive_manifest = bucket.blob(f"archive/{sha}/manifest.yaml")
        archive_manifest.upload_from_string(serialized_manifest, content_type="application/yaml")
        original_archive = bucket.blob(f"archive/{sha}/evidence/original-manifest.yaml")
        if not original_archive.exists():
            bucket.copy_blob(staged_blob, bucket, new_name=original_archive.name)
        staged_prefix = f"staging/{sha}/"
        for staged_artifact in bucket.list_blobs(prefix=staged_prefix):
            relative_name = staged_artifact.name[len(staged_prefix):]
            if not relative_name or relative_name.startswith("checkpoints/"):
                continue
            destination_name = f"archive/{sha}/evidence/{relative_name}"
            if not bucket.blob(destination_name).exists():
                bucket.copy_blob(staged_artifact, bucket, new_name=destination_name)
        artifact = {
            "manifest_uri": f"gs://{BUCKET}/{approved_blob.name}",
            "manifest_sha256": hashlib.sha256(manifest_yaml(manifest).encode("utf-8")).hexdigest(),
            "status": "APPROVED", "ingested_at": utc_now(),
            "extraction_uri": selected_extraction_uri,
            "full_text_uri": selected_full_text_uri,
            "table_review_count": len(manifest.get("review", {}).get("table_review_pending", [])),
        }
        _set_ingestion_status(driver, sha, "APPROVED", reviewer=reviewer, reviewNote=note, approvedAt=utc_now())
        publish_manifest_neo4j(driver, manifest, artifact)
        _set_ingestion_status(driver, sha, "PUBLISHED", reviewer=reviewer, publishedAt=utc_now(), lastError=None)
    return {"sha256": sha, "status": "PUBLISHED", "manifest_uri": artifact["manifest_uri"]}


def generate_embeddings_batch(batch_size: int = 16) -> dict[str, int]:
    """Backfill missing 768-dimensional multilingual embeddings in Neo4j."""
    if not NEO4J_URI or not NEO4J_PASSWORD:
        raise RuntimeError("Neo4j no está configurado")
    model = os.getenv("EMBEDDING_MODEL", "text-multilingual-embedding-002")
    client = vertex_client(EMBEDDING_LOCATION)
    totals = {"ContentBlock": 0, "TableRow": 0}
    with GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD)) as driver:
        for label, identifier, text_property in (("ContentBlock", "blockId", "text"), ("TableRow", "rowId", "text")):
            while True:
                with driver.session() as session:
                    rows = list(session.run(
                        f"MATCH (n:{label}) WHERE n.embedding IS NULL AND trim(coalesce(n.{text_property},'')) <> '' RETURN n.{identifier} AS id, n.{text_property} AS text LIMIT $limit",
                        limit=batch_size,
                    ))
                if not rows:
                    break
                ids = [row["id"] for row in rows]
                texts = [row["text"] for row in rows]
                response = client.models.embed_content(
                    model=model, contents=texts,
                    config=types.EmbedContentConfig(task_type="RETRIEVAL_DOCUMENT", output_dimensionality=768),
                )
                vectors = [embedding.values for embedding in response.embeddings]
                with driver.session() as session:
                    session.execute_write(lambda tx: tx.run(
                        f"UNWIND $items AS item MATCH (n:{label} {{{identifier}:item.id}}) SET n.embedding=item.embedding, n.embeddingModel=$model",
                        items=[{"id": item_id, "embedding": vector} for item_id, vector in zip(ids, vectors)], model=model,
                    ).consume())
                totals[label] += len(ids)
    return totals
