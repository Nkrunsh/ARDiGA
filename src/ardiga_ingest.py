"""Deterministic ingestion helpers for scanned university decrees.

The cloud runtime supplies OCR/VLM output; checksums, canonical manifests,
validation, review states, and Neo4j publication remain deterministic.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
import uuid
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

STATUSES = {"DISCOVERED", "EXTRACTING", "REVIEW_REQUIRED", "APPROVED", "PUBLISHED", "FAILED"}
ALLOWED_ASSERTION_PREDICATES = {
    "AMENDS", "REPEALS", "SUPERSEDES", "ESTABLISHES", "APPLIES_TO",
    "HAS_COURSE", "REQUIRES", "EQUIVALENT_TO", "HAS_EGRESS_RULE",
}
MANIFEST_SCHEMA_VERSION = "1.0"
ETL_VERSION = "1.3.3"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_slug(value: str) -> str:
    """Filesystem-safe ID. In particular, resolution slashes never become paths."""
    result = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._-")
    return result[:120] or "documento"


def normalize_resolution(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip()
    raw = re.sub(r"^\s*resolution\s*:\s*", "", raw, flags=re.I)
    number = r"\d+(?:[\s_-]+BIS(?:[\s_-]+[A-Z])?)?"
    match = re.search(rf"(?<!\d)({number})\s*/\s*(\d{{4}})(?!\d)", raw, re.I)
    if match:
        number_part, year = match.group(1), match.group(2)
    else:
        # Accept historical sidecar IDs such as 45-2015 and filename form 2015-45.
        year_first = re.fullmatch(rf"\s*(20\d{{2}})[_-]({number})\s*", raw, re.I)
        number_first = re.fullmatch(rf"\s*({number})[_-](20\d{{2}})\s*", raw, re.I)
        if year_first:
            year, number_part = year_first.group(1), year_first.group(2)
        elif number_first:
            number_part, year = number_first.group(1), number_first.group(2)
        else:
            return None
    canonical_number = "-".join(re.findall(r"\d+|[A-Za-z]+", number_part)).upper()
    return f"{canonical_number}/{year}"


def resolution_hint_from_name(path: Path) -> str | None:
    # Filenames are hints only; the PDF evidence remains authoritative.
    match = re.search(r"(?:^|[_-])(\d{4})[-_](\d+(?:[-_]BIS(?:[-_][A-Z])?)?)(?:[-_]|$)", path.stem, re.I)
    if match:
        return normalize_resolution(f"{match.group(2).replace('_', '-')}/{match.group(1)}")
    match = re.search(r"(?:^|[_-])(\d+(?:[-_]BIS(?:[-_][A-Z])?)?)[-_](\d{4})(?:[-_]|$)", path.stem, re.I)
    return normalize_resolution(f"{match.group(1).replace('_', '-')}/{match.group(2)}") if match else None


def load_legacy_sidecar(pdf_path: Path) -> dict[str, Any] | None:
    candidate = pdf_path.with_suffix(".yaml")
    if not candidate.exists():
        candidate = pdf_path.with_suffix(".yml")
    if not candidate.exists():
        return None
    try:
        data = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"_legacy_parse_error": "El YAML no contiene un objeto."}
    except Exception as exc:
        return {"_legacy_parse_error": str(exc)}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temp.replace(path)


def _quarantine_bad_json(path: Path) -> Path:
    """Keep a malformed checkpoint for diagnosis, then free its canonical path."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    quarantined = path.with_name(f"{path.name}.corrupt-{stamp}")
    path.replace(quarantined)
    return quarantined


def _read_checkpoint_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        quarantined = _quarantine_bad_json(path)
        print(f"Checkpoint JSON inválido; se conservó como {quarantined}: {exc}")
        raise


def _load_registry(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "1.0", "documents": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value.get("documents"), dict):
            return value
    except Exception:
        pass
    raise ValueError(f"Registro de ingesta ilegible; no se sobrescribirá: {path}")


def _set_record(registry: dict[str, Any], checksum: str, record: dict[str, Any]) -> None:
    registry["documents"][checksum] = record


def _fold_text(value: Any) -> str:
    decomposed = unicodedata.normalize("NFKD", str(value)).casefold()
    no_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    no_marks = re.sub(r"\s+", " ", no_marks)
    return re.sub(r"\s*([/.,:;()°º-])\s*", r"\1", no_marks).strip()


def _extract_resolution_evidence(blocks: list[dict[str, Any]]) -> tuple[str | None, dict[str, Any] | None]:
    number = r"\d+(?:[\s-]+BIS(?:[\s-]+[A-Z])?)?"
    pattern = re.compile(rf"(?:resoluci[oó]n|decreto)(?:\s+(?:universitario|exento|n[º°o.]?))*[^\d]{{0,30}}({number}\s*[/\-]\s*20\d{{2}})", re.I)
    for block in blocks:
        text = str(block.get("text", ""))
        match = pattern.search(text)
        if match:
            literal = match.group(1)
            return normalize_resolution(literal), {"quote": literal, "page": block.get("page"), "bbox": block.get("bbox"), "confidence": 0.8, "source_method": "deterministic_text"}
    return None, None


def build_canonical_manifest(candidate: dict[str, Any], extraction: dict[str, Any],
                             pdf_path: Path, checksum: str,
                             legacy: dict[str, Any] | None = None) -> tuple[dict[str, Any], list[str]]:
    """Normalize model output and flag unsupported/conflicting metadata for review."""
    # Checkpoints can outlive an ETL deployment. Normalize Docling/VLM header
    # objects at the canonical boundary so old checkpoints still satisfy the
    # manifest contract and downstream Neo4j array properties remain scalar.
    extraction = dict(extraction)
    canonical_tables = []
    for table in extraction.get("tables", []):
        if not isinstance(table, dict):
            continue
        canonical_table = dict(table)
        columns = canonical_table.get("columns", [])
        canonical_table["columns"] = [
            str(column.get("text") or "") if isinstance(column, dict) else str(column or "")
            for column in columns
        ] if isinstance(columns, list) else []
        canonical_tables.append(canonical_table)
    extraction["tables"] = canonical_tables
    candidate = candidate if isinstance(candidate, dict) else {}
    meta = candidate.get("metadata", candidate)
    if not isinstance(meta, dict):
        meta = {}
    evidence = candidate.get("evidence", {})
    if not isinstance(evidence, dict):
        evidence = {}
    review: list[str] = []
    conflicts = candidate.get("metadata_conflicts") or []
    if conflicts:
        review.append("El agente detectó discrepancias entre fuentes: " + "; ".join(map(str, conflicts)))
    evidence_by_page: dict[int | None, str] = {}
    for block in extraction.get("blocks", []):
        page = block.get("page")
        evidence_by_page[page] = evidence_by_page.get(page, "") + "\n" + str(block.get("text", ""))
    for table in extraction.get("tables", []):
        page = table.get("page")
        cell_text = " ".join(str(cell.get("text", "") if isinstance(cell, dict) else cell)
                              for row in table.get("rows", []) for cell in (row if isinstance(row, list) else row.get("cells", [])))
        evidence_by_page[page] = evidence_by_page.get(page, "") + "\n" + cell_text

    def evidence_is_verifiable(evidence_value: Any) -> bool:
        entries = evidence_value if isinstance(evidence_value, list) else [evidence_value]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if entry.get("source_method") in {"input_folder", "input_filename", "legacy_sidecar"} and entry.get("source_uri"):
                return True
            if not entry.get("quote"):
                continue
            quote = _fold_text(entry["quote"])
            page = entry.get("page")
            if isinstance(page, str):
                page_match = re.search(r"\d+", page)
                page = int(page_match.group()) if page_match else None
            source_text = evidence_by_page.get(page, "") if page is not None else "\n".join(evidence_by_page.values())
            if quote and quote in _fold_text(source_text):
                return True
        return False

    raw_resolution = meta.get("resolution_number_raw") or meta.get("resolutionNumberRaw") or meta.get("resolution")
    normalized = normalize_resolution(meta.get("resolution_number_normalized") or meta.get("resolutionNumberNormalized") or raw_resolution)
    resolution_ev = evidence.get("resolution_number") or evidence.get("resolution") or evidence.get("resolution_number_raw")
    if not normalized:
        normalized, deterministic_evidence = _extract_resolution_evidence(extraction.get("blocks", []))
        if normalized:
            raw_resolution = deterministic_evidence["quote"]
            resolution_ev = deterministic_evidence
            evidence["resolution_number"] = deterministic_evidence
    filename_hint = resolution_hint_from_name(pdf_path)
    if normalized and filename_hint and normalized != filename_hint:
        review.append(f"Conflicto entre resolución extraída ({normalized}) y nombre de archivo ({filename_hint}).")
    if not normalized:
        review.append("No se pudo confirmar número/año de resolución con la extracción.")
    if normalized and not evidence_is_verifiable(resolution_ev):
        review.append("La resolución carece de una cita literal verificable en la extracción.")

    # Sidecar metadata is a comparison source, never silently treated as PDF evidence.
    if legacy:
        old_res = normalize_resolution(legacy.get("resolution_number_raw") or legacy.get("resolution") or legacy.get("document_id") or legacy.get("document-id"))
        if old_res and normalized and old_res != normalized:
            review.append(f"Conflicto entre YAML heredado ({old_res}) y PDF/modelo ({normalized}).")

    known_fields = (
        "issue_date", "legal_valid_from", "legal_valid_to", "career_id", "career_name",
        "plan_name", "plan_id", "act_type", "applies_to_cohorts", "amends", "repeals",
        "supersedes", "title",
    )
    values: dict[str, Any] = {}
    aliases = {
        "issue_date": ("issue_date", "issued_at", "fecha_emision"),
        "legal_valid_from": ("legal_valid_from", "valid_from", "fecha_vigencia_inicio"),
        "legal_valid_to": ("legal_valid_to", "valid_to", "fecha_vigencia_fin"),
        "career_id": ("career_id", "carrera_id"), "career_name": ("career_name", "career", "carrera"),
        "plan_name": ("plan_name", "study_plan", "plan_estudio"), "plan_id": ("plan_id",),
        "act_type": ("act_type", "document_type", "tipo_acto"),
        "applies_to_cohorts": ("applies_to_cohorts", "cohorts", "cohortes"),
        "amends": ("amends", "modifica_a", "modifica"), "repeals": ("repeals", "deroga_a", "deroga"),
        "supersedes": ("supersedes", "reemplaza_a"), "title": ("title", "official_title", "titulo_oficial", "titulo"),
    }
    career_hint = None
    for hint in (pdf_path.parent.name, pdf_path.stem.split("_")[0] if "_" in pdf_path.stem else None):
        if hint and re.fullmatch(r"[A-Z][A-Z0-9]{1,7}", hint.upper()):
            career_hint = hint.upper()
            break
    for field in known_fields:
        val = next((meta.get(alias) for alias in aliases[field] if meta.get(alias) not in (None, "", [])), None)
        if field == "career_id":
            if val is None and career_hint:
                val = career_hint
            elif val and career_hint and str(val).strip().upper() != career_hint:
                review.append(f"career_id ({val}) no coincide con la carrera indicada por la ruta/nombre ({career_hint}).")
        if field in {"amends", "repeals", "supersedes", "applies_to_cohorts"}:
            val = val or []
            if isinstance(val, str):
                val = [val]
            val = [x for x in val if x not in (None, "", "N/D")]
        values[field] = val
        if val not in (None, []):
            field_evidence = evidence.get(field) or next((evidence.get(alias) for alias in aliases[field] if evidence.get(alias)), None)
            if field == "career_id" and career_hint and str(val).strip().upper() == career_hint and not evidence_is_verifiable(field_evidence):
                path_source = str(pdf_path.parent if pdf_path.parent.name.upper() == career_hint else pdf_path)
                field_evidence = {"quote": career_hint, "page": None, "source_method": "input_folder" if pdf_path.parent.name.upper() == career_hint else "input_filename", "source_uri": path_source}
                evidence[field] = field_evidence
            if not evidence_is_verifiable(field_evidence):
                review.append(f"El campo {field} no tiene cita literal verificable en la extracción.")

    for field in ("issue_date", "legal_valid_from", "legal_valid_to"):
        value = values.get(field)
        if value:
            text = str(value)
            if not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", text):
                review.append(f"Fecha {field} con formato no reconocido: {text}")
    date_values = [str(values.get(k)) for k in ("issue_date", "legal_valid_from", "legal_valid_to") if values.get(k)]
    inferred_precision = "day" if any(len(x) == 10 for x in date_values) else "month" if any(len(x) == 7 for x in date_values) else "year" if date_values else "unknown"
    values["date_precision"] = meta.get("date_precision") or inferred_precision
    start, end = values.get("legal_valid_from"), values.get("legal_valid_to")
    if start and end and str(start) > str(end):
        review.append("El intervalo de vigencia tiene fecha final anterior a la inicial.")
    for cohort in values.get("applies_to_cohorts", []):
        periods = [cohort.get(k) for k in ("from", "to") if cohort.get(k)] if isinstance(cohort, dict) else re.findall(r"\d{6}", str(cohort))
        if not periods or any(not re.fullmatch(r"\d{6}", str(p)) for p in periods):
            review.append(f"Cohorte con formato no YYYYMM: {cohort}")
        elif len(periods) > 1 and periods[0] > periods[1]:
            review.append(f"Intervalo de cohortes invertido: {cohort}")
    for field in ("amends", "repeals", "supersedes"):
        for reference in values.get(field, []):
            normalized_ref = normalize_resolution(reference.get("resolution") if isinstance(reference, dict) else reference)
            if not normalized_ref:
                review.append(f"Referencia normativa no reconocida en {field}: {reference}")

    doc_id = f"resolution:{normalized}" if normalized else f"unresolved:{checksum[:20]}"
    raw_assertions = candidate.get("assertions", [])
    if not isinstance(raw_assertions, list):
        review.append("La salida de afirmaciones no es una lista.")
        raw_assertions = []
    if any(not isinstance(item, dict) for item in raw_assertions):
        review.append("La salida incluye afirmaciones con formato inválido.")
    manifest = {
        "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
        "etl_version": ETL_VERSION,
        "document_id": doc_id,
        "document_version_id": checksum,
        "source": {"filename": pdf_path.name, "sha256": checksum},
        "metadata": {"resolution_number_raw": raw_resolution, "resolution_number_normalized": normalized, **values},
        "evidence": evidence,
        "assertions": [item for item in raw_assertions if isinstance(item, dict)],
        "extraction": {
            "model": candidate.get("model"), "created_at": _now(),
            "docling_version": extraction.get("docling_version"),
            "page_count": extraction.get("page_count"),
            "pages": extraction.get("pages", []),
            "pages_without_extracted_items": extraction.get("pages_without_extracted_items", []),
        },
        "review": {"required": bool(review), "reasons": list(dict.fromkeys(review))},
        "content": {k: v for k, v in extraction.items() if k not in {"docling_version", "page_count", "pages", "pages_without_extracted_items"}},
    }
    for index, assertion in enumerate(manifest["assertions"]):
        if not isinstance(assertion, dict):
            review.append(f"Afirmación {index} no tiene estructura de objeto.")
            continue
        predicate = str(assertion.get("predicate", "")).upper()
        proof = assertion.get("evidence") or {}
        if not isinstance(proof, dict):
            proof = {}
            assertion["evidence"] = proof
        if predicate not in ALLOWED_ASSERTION_PREDICATES:
            review.append(f"Afirmación {index} tiene predicado fuera del vocabulario permitido.")
        if not proof.get("quote") or proof.get("page") is None:
            review.append(f"Afirmación {index} carece de cita literal o página.")
        elif not evidence_is_verifiable(proof):
            review.append(f"Afirmación {index} no se pudo verificar contra la extracción.")
        for temporal_field in ("valid_from", "valid_to"):
            temporal_value = assertion.get(temporal_field)
            if temporal_value and not re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", str(temporal_value)):
                review.append(f"Afirmación {index} tiene fecha inválida en {temporal_field}.")
    manifest["review"]["required"] = bool(review)
    manifest["review"]["reasons"] = list(dict.fromkeys(review))
    return manifest, list(dict.fromkeys(review))


def manifest_yaml(manifest: dict[str, Any]) -> str:
    return yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False, width=120)


def _archive_sidecar(pdf_path: Path, source_archive: Path, checksum: str) -> str | None:
    sidecar = pdf_path.with_suffix(".yaml")
    if not sidecar.exists():
        sidecar = pdf_path.with_suffix(".yml")
    if not sidecar.exists():
        return None
    target = source_archive / safe_slug(pdf_path.stem) / f"{checksum}.source{sidecar.suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        shutil.copy2(sidecar, target)
    return str(target)


def ingest_batch(input_dir: Path, staging_dir: Path, checkpoint_dir: Path,
                 approved_dir: Path, source_archive_dir: Path,
                 extractor: Callable[[Path, Path], dict[str, Any]],
                 metadata_agent: Callable[[dict[str, Any], dict[str, Any] | None], dict[str, Any]],
                 publisher: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
                 registry_path: Path | None = None,
                 approve_clean: bool = True,
                 remove_legacy_sidecar: bool = True,
                 status_callback: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Process all PDFs independently; exact published hashes are skipped."""
    if publisher is None:
        raise ValueError("publisher es obligatorio: sin confirmación de Neo4j no se puede marcar PUBLISHED")
    registry_path = registry_path or checkpoint_dir / "ingestion_registry.json"
    registry = _load_registry(registry_path)
    results: list[dict[str, Any]] = []
    for pdf in sorted(input_dir.rglob("*.pdf")):
        checksum = sha256_file(pdf)
        prior = registry["documents"].get(checksum, {})
        if prior.get("status") == "PUBLISHED":
            results.append({"filename": pdf.name, "sha256": checksum, "status": "SKIPPED_PUBLISHED"})
            continue
        base = safe_slug(pdf.stem)
        cp_dir = checkpoint_dir / base / checksum / ETL_VERSION
        cp_dir.mkdir(parents=True, exist_ok=True)
        record = {**prior, "document_version_id": checksum, "filename": pdf.name,
                  "source_path": str(pdf), "status": "DISCOVERED", "updated_at": _now(), "last_error": None}
        _set_record(registry, checksum, record)
        def persist_status() -> None:
            _json_write(registry_path, registry)
            if status_callback:
                try:
                    status_callback({"sha256": checksum, "document_id": record.get("document_id"),
                                     "filename": record.get("filename"), "status": record["status"],
                                     "updated_at": record["updated_at"], "last_error": record.get("last_error"),
                                     "extraction_uri": record.get("extraction_uri"), "full_text_uri": record.get("full_text_uri")})
                except Exception as status_exc:
                    print(f"No se pudo sincronizar estado intermedio de Neo4j ({record['status']}): {status_exc}")
        persist_status()
        try:
            legacy = load_legacy_sidecar(pdf)
            source_sidecar_uri = _archive_sidecar(pdf, source_archive_dir, checksum) if legacy else None
            record["status"] = "EXTRACTING"
            record["updated_at"] = _now()
            persist_status()
            extraction_path = cp_dir / "extraction.json"
            if extraction_path.exists():
                try:
                    extraction = _read_checkpoint_json(extraction_path)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    extraction = extractor(pdf, cp_dir)
                    _json_write(extraction_path, extraction)
            else:
                extraction = extractor(pdf, cp_dir)
                _json_write(extraction_path, extraction)
            candidate_path = cp_dir / "metadata_candidate.json"
            if candidate_path.exists():
                try:
                    candidate = _read_checkpoint_json(candidate_path)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    agent_extraction = {**extraction, "_checkpoint_dir": str(cp_dir)}
                    candidate = metadata_agent(agent_extraction, legacy)
                    _json_write(candidate_path, candidate)
            else:
                agent_extraction = {**extraction, "_checkpoint_dir": str(cp_dir)}
                candidate = metadata_agent(agent_extraction, legacy)
                _json_write(candidate_path, candidate)
            manifest_path = staging_dir / "manifests" / base / f"{checksum}.yaml"
            if manifest_path.exists():
                cached_manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
            else:
                cached_manifest = None
            if cached_manifest and cached_manifest.get("etl_version") == ETL_VERSION:
                manifest = cached_manifest
                review_reasons = list(manifest.get("review", {}).get("reasons", []))
            else:
                manifest, review_reasons = build_canonical_manifest(candidate, extraction, pdf, checksum, legacy)
            for other_sha, other_record in registry["documents"].items():
                if other_sha != checksum and other_record.get("document_id") == manifest["document_id"] and other_record.get("status") == "PUBLISHED":
                    review_reasons.append("Misma resolución ya publicada con otro SHA-256; revisar si es nueva digitalización o revisión documental.")
            review_reasons = list(dict.fromkeys(review_reasons))
            table_reviews = [{"table_index": t.get("table_index"), "page": t.get("page"), "table_type": t.get("table_type"),
                              "reason": t.get("review_reasons") or ["Extracción visual incompleta"]}
                             for t in manifest.get("content", {}).get("tables", []) if t.get("review_required")]
            manifest["review"] = {"required": bool(review_reasons), "reasons": review_reasons,
                                  "table_review_pending": table_reviews}
            manifest["source"]["legacy_sidecar"] = source_sidecar_uri
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.write_text(manifest_yaml(manifest), encoding="utf-8")
            extraction_artifact = staging_dir / "extractions" / base / f"{checksum}.json"
            _json_write(extraction_artifact, extraction)
            full_text_artifact = staging_dir / "texts" / base / f"{checksum}.md"
            full_text_artifact.parent.mkdir(parents=True, exist_ok=True)
            full_text_artifact.write_text(str(extraction.get("full_text") or "\n\n".join(b.get("text", "") for b in extraction.get("blocks", []))), encoding="utf-8")
            record.update({"document_id": manifest["document_id"], "status": "REVIEW_REQUIRED" if review_reasons else "APPROVED",
                           "manifest_staging_uri": str(manifest_path), "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
                           "extraction_uri": str(extraction_artifact), "full_text_uri": str(full_text_artifact), "review_reasons": review_reasons,
                           "table_review_count": len(table_reviews), "updated_at": _now()})
            persist_status()
            if review_reasons or not approve_clean:
                results.append({"filename": pdf.name, "sha256": checksum, "status": "REVIEW_REQUIRED", "reasons": review_reasons})
                continue

            archive_path = approved_dir / base / f"{checksum}.yaml"
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            if not archive_path.exists():
                shutil.copy2(manifest_path, archive_path)
            record.update({"status": "APPROVED", "manifest_uri": str(archive_path), "manifest_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest(), "updated_at": _now()})
            persist_status()
            if source_sidecar_uri:
                record["legacy_sidecar_archive_uri"] = source_sidecar_uri
            if publisher:
                publisher(manifest, {"manifest_uri": str(archive_path), "manifest_sha256": record["manifest_sha256"],
                                     "status": "APPROVED", "ingested_at": _now(),
                                     "table_review_count": len(table_reviews),
                                     "extraction_uri": record.get("extraction_uri"), "full_text_uri": record.get("full_text_uri")})
            record.update({"status": "PUBLISHED", "published_at": _now(), "updated_at": _now(), "last_error": None})
            persist_status()
            if legacy and remove_legacy_sidecar:
                sidecar = pdf.with_suffix(".yaml") if pdf.with_suffix(".yaml").exists() else pdf.with_suffix(".yml")
                if sidecar.exists() and source_sidecar_uri:
                    sidecar.unlink()
            results.append({"filename": pdf.name, "sha256": checksum, "status": "PUBLISHED",
                            "document_id": record["document_id"], "table_review_count": len(table_reviews)})
        except Exception as exc:
            record.update({"status": "FAILED", "last_error": f"{type(exc).__name__}: {exc}", "updated_at": _now()})
            persist_status()
            results.append({"filename": pdf.name, "sha256": checksum, "status": "FAILED", "error": record["last_error"]})
    counts = {name: sum(1 for x in results if x["status"] == name) for name in
              ("PUBLISHED", "SKIPPED_PUBLISHED", "REVIEW_REQUIRED", "FAILED")}
    return {"run_id": str(uuid.uuid4()), "started_at": _now(), "counts": counts, "documents": results,
            "registry_path": str(registry_path)}


def approve_staged_document(checksum: str, staging_dir: Path, checkpoint_dir: Path,
                            approved_dir: Path, publisher: Callable[[dict[str, Any], dict[str, Any]], None],
                            reviewer: str, note: str = "") -> dict[str, Any]:
    """Human approval path for a staged manifest; records who approved it."""
    registry_path = checkpoint_dir / "ingestion_registry.json"
    registry = _load_registry(registry_path)
    record = registry["documents"].get(checksum)
    if not record or record.get("status") not in {"REVIEW_REQUIRED", "APPROVED", "FAILED"}:
        raise ValueError(f"No existe documento pendiente de revisión para SHA-256 {checksum}")
    base = safe_slug(Path(record["filename"]).stem)
    manifest_path = staging_dir / "manifests" / base / f"{checksum}.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not manifest.get("metadata", {}).get("resolution_number_normalized"):
        raise ValueError("La resolución sigue sin identificarse. Corrija el manifiesto con evidencia antes de aprobar.")
    manifest["review"] = {"required": False, "reasons": [], "human_review": {"reviewer": reviewer, "note": note, "reviewed_at": _now()}}
    manifest_path.write_text(manifest_yaml(manifest), encoding="utf-8")
    archive_path = approved_dir / base / f"{checksum}.yaml"
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(manifest_path, archive_path)
    manifest_sha = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    record.update({"status": "APPROVED", "manifest_uri": str(archive_path), "manifest_sha256": manifest_sha,
                   "reviewer": reviewer, "review_note": note, "updated_at": _now()})
    try:
        publisher(manifest, {"manifest_uri": str(archive_path), "manifest_sha256": manifest_sha,
                             "status": "APPROVED", "ingested_at": _now(),
                             "extraction_uri": record.get("extraction_uri"), "full_text_uri": record.get("full_text_uri")})
    except Exception as exc:
        record.update({"status": "FAILED", "last_error": f"{type(exc).__name__}: {exc}", "updated_at": _now()})
        _json_write(registry_path, registry)
        raise
    record.update({"status": "PUBLISHED", "published_at": _now(), "updated_at": _now(), "last_error": None})
    _json_write(registry_path, registry)
    source_pdf = Path(record.get("source_path", ""))
    for sidecar in (source_pdf.with_suffix(".yaml"), source_pdf.with_suffix(".yml")):
        if sidecar.exists() and manifest.get("source", {}).get("legacy_sidecar"):
            sidecar.unlink()
    return {"document_id": manifest["document_id"], "sha256": checksum, "status": "PUBLISHED", "manifest_uri": str(archive_path)}


NEO4J_SCHEMA = [
    "CREATE CONSTRAINT source_document_id IF NOT EXISTS FOR (n:SourceDocument) REQUIRE n.documentId IS UNIQUE",
    "CREATE CONSTRAINT document_version_id IF NOT EXISTS FOR (n:DocumentVersion) REQUIRE n.versionId IS UNIQUE",
    "CREATE CONSTRAINT article_id IF NOT EXISTS FOR (n:Article) REQUIRE n.articleId IS UNIQUE",
    "CREATE CONSTRAINT content_block_id IF NOT EXISTS FOR (n:ContentBlock) REQUIRE n.blockId IS UNIQUE",
    "CREATE CONSTRAINT table_id IF NOT EXISTS FOR (n:Table) REQUIRE n.tableId IS UNIQUE",
    "CREATE CONSTRAINT table_row_id IF NOT EXISTS FOR (n:TableRow) REQUIRE n.rowId IS UNIQUE",
    "CREATE CONSTRAINT table_cell_id IF NOT EXISTS FOR (n:TableCell) REQUIRE n.cellId IS UNIQUE",
    "CREATE CONSTRAINT evidence_anchor_id IF NOT EXISTS FOR (n:EvidenceAnchor) REQUIRE n.anchorId IS UNIQUE",
    "CREATE CONSTRAINT extraction_run_id IF NOT EXISTS FOR (n:ExtractionRun) REQUIRE n.runId IS UNIQUE",
    "CREATE CONSTRAINT metadata_manifest_id IF NOT EXISTS FOR (n:MetadataManifest) REQUIRE n.manifestId IS UNIQUE",
    "CREATE CONSTRAINT ingestion_sha IF NOT EXISTS FOR (n:IngestionRecord) REQUIRE n.sha256 IS UNIQUE",
    "CREATE CONSTRAINT assertion_id IF NOT EXISTS FOR (n:Assertion) REQUIRE n.assertionId IS UNIQUE",
    "CREATE CONSTRAINT study_plan_id IF NOT EXISTS FOR (n:StudyPlan) REQUIRE n.planId IS UNIQUE",
    "CREATE CONSTRAINT plan_version_id IF NOT EXISTS FOR (n:PlanVersion) REQUIRE n.planVersionId IS UNIQUE",
    "CREATE CONSTRAINT course_id IF NOT EXISTS FOR (n:Course) REQUIRE n.courseId IS UNIQUE",
    "CREATE CONSTRAINT egress_rule_id IF NOT EXISTS FOR (n:EgressRule) REQUIRE n.ruleId IS UNIQUE",
    "CREATE FULLTEXT INDEX decree_number_fulltext IF NOT EXISTS FOR (n:SourceDocument) ON EACH [n.resolutionNumberNormalized, n.title]",
    "CREATE FULLTEXT INDEX content_text IF NOT EXISTS FOR (n:ContentBlock) ON EACH [n.text]",
    "CREATE FULLTEXT INDEX row_text IF NOT EXISTS FOR (n:TableRow) ON EACH [n.text, n.normalizedText]",
    "CREATE INDEX assertion_valid_from IF NOT EXISTS FOR (n:Assertion) ON (n.validFrom)",
    "CREATE INDEX assertion_known_from IF NOT EXISTS FOR (n:Assertion) ON (n.knownFrom)",
    "CREATE INDEX plan_version_cohort IF NOT EXISTS FOR (n:PlanVersion) ON (n.cohortStart, n.cohortEnd)",
    "CREATE VECTOR INDEX content_block_embedding IF NOT EXISTS FOR (n:ContentBlock) ON (n.embedding) OPTIONS {indexConfig: {`vector.dimensions`: 768, `vector.similarity_function`: 'cosine'}}",
    "CREATE VECTOR INDEX table_row_embedding IF NOT EXISTS FOR (n:TableRow) ON (n.embedding) OPTIONS {indexConfig: {`vector.dimensions`: 768, `vector.similarity_function`: 'cosine'}}",
]


def ensure_neo4j_schema(driver: Any) -> None:
    with driver.session() as session:
        for statement in NEO4J_SCHEMA:
            session.run(statement).consume()


def export_graph_reference_and_reset(driver: Any, export_path: Path) -> dict[str, int]:
    """Export an inspectable JSON snapshot before destructive test-graph reset."""
    export_path.parent.mkdir(parents=True, exist_ok=True)
    with driver.session() as session:
        rows = session.run("MATCH (n) OPTIONAL MATCH (n)-[r]->(m) RETURN n, type(r) AS type, properties(r) AS rel, m")
        snapshot = []
        for row in rows:
            snapshot.append({"node": dict(row["n"]), "node_labels": list(row["n"].labels),
                             "relationship_type": row["type"], "relationship": row["rel"],
                             "target": dict(row["m"]) if row["m"] is not None else None,
                             "target_labels": list(row["m"].labels) if row["m"] is not None else []})
        _json_write(export_path, {"exported_at": _now(), "records": snapshot})
        session.run("MATCH (n) DETACH DELETE n").consume()
    ensure_neo4j_schema(driver)
    return {"export_records": len(snapshot)}


def publish_manifest_neo4j(driver: Any, manifest: dict[str, Any], artifact: dict[str, Any]) -> None:
    """Publish one approved manifest and its evidence tree in one Neo4j transaction."""
    meta = manifest["metadata"]
    doc_id, version_id = manifest["document_id"], manifest["document_version_id"]
    manifest_id = hashlib.sha256((version_id + artifact["manifest_sha256"]).encode()).hexdigest()
    run_id = hashlib.sha256((version_id + artifact["manifest_sha256"] + MANIFEST_SCHEMA_VERSION).encode()).hexdigest()
    content = manifest.get("content") or {}
    plan_name = meta.get("plan_name")
    record = {"sha256": version_id, "documentId": doc_id, "status": "PUBLISHED", "updatedAt": _now(),
              "manifestUri": artifact["manifest_uri"], "manifestSha256": artifact["manifest_sha256"]}

    def tx_work(tx: Any) -> None:
        def supersede_prior_assertions(assertion_id: str, predicate: str, known_from: str,
                                       subject_json: str | None = None) -> None:
            tx.run("""
            MATCH (d:SourceDocument {documentId:$docId})-[:HAS_VERSION]->(:DocumentVersion)-[:HAS_ASSERTION]->(old:Assertion)
            MATCH (new:Assertion {assertionId:$assertionId})
            WHERE old.predicate=$predicate AND old.assertionId<>$assertionId AND old.knownTo IS NULL
              AND ($subjectJson IS NULL OR old.subjectJson=$subjectJson)
            SET old.knownTo=$knownFrom
            MERGE (new)-[:SUPERSEDES]->(old)
            """, docId=doc_id, assertionId=assertion_id, predicate=predicate,
                 knownFrom=known_from, subjectJson=subject_json).consume()

        tx.run("""
        MERGE (d:SourceDocument {documentId:$docId})
        SET d.resolutionNumberRaw=$raw, d.resolutionNumberNormalized=$normalized,
            d.title=$title, d.careerId=$careerId
        MERGE (v:DocumentVersion {versionId:$versionId})
        SET v.sha256=$versionId, v.sourceFilename=$filename, v.issuedAt=$issueDate,
            v.legalValidFrom=$validFrom, v.legalValidTo=$validTo,v.datePrecision=$datePrecision
        MERGE (d)-[:HAS_VERSION]->(v)
        MERGE (m:MetadataManifest {manifestId:$manifestId})
        SET m.uri=$uri, m.sha256=$manifestSha, m.schemaVersion=$schema, m.status='APPROVED'
        MERGE (v)-[:HAS_MANIFEST]->(m)
        MERGE (run:ExtractionRun {runId:$runId})
        ON CREATE SET run.createdAt=$createdAt
        SET run.model=$model, run.status='PUBLISHED'
        MERGE (v)-[:PROCESSED_BY]->(run)
        MERGE (ir:IngestionRecord {sha256:$versionId})
        SET ir.documentId=$docId, ir.status='PUBLISHED', ir.manifestUri=$uri,
            ir.manifestSha256=$manifestSha, ir.updatedAt=datetime($updatedAt), ir.lastError=null,
            ir.tableReviewCount=$tableReviewCount,ir.extractionUri=$extractionUri,ir.fullTextUri=$fullTextUri
        """, docId=doc_id, raw=meta.get("resolution_number_raw"), normalized=meta.get("resolution_number_normalized"),
             title=meta.get("title"), careerId=meta.get("career_id"), versionId=version_id,
             filename=manifest["source"]["filename"], issueDate=meta.get("issue_date"),
             validFrom=meta.get("legal_valid_from"), validTo=meta.get("legal_valid_to"),
             datePrecision=meta.get("date_precision", "unknown"), manifestId=manifest_id,
             uri=artifact["manifest_uri"], manifestSha=artifact["manifest_sha256"], schema=MANIFEST_SCHEMA_VERSION,
             tableReviewCount=artifact.get("table_review_count", len(manifest.get("review", {}).get("table_review_pending", []))),
             extractionUri=artifact.get("extraction_uri"), fullTextUri=artifact.get("full_text_uri"),
             runId=run_id, model=manifest.get("extraction", {}).get("model"), createdAt=manifest.get("extraction", {}).get("created_at"), updatedAt=record["updatedAt"])
        for field, rel_type in (("amends", "AMENDS"), ("repeals", "REPEALS"), ("supersedes", "SUPERSEDES")):
            for reference in meta.get(field, []) or []:
                ref_value = reference.get("resolution") if isinstance(reference, dict) else reference
                normalized_ref = normalize_resolution(ref_value)
                if not normalized_ref:
                    continue
                target_id = f"resolution:{normalized_ref}"
                tx.run(f"""
                MATCH (src:SourceDocument {{documentId:$sourceId}})
                MERGE (target:SourceDocument {{documentId:$targetId}})
                MERGE (src)-[r:{rel_type}]->(target)
                ON CREATE SET r.evidenceVersionId=$versionId
                """, sourceId=doc_id, targetId=target_id, versionId=version_id)
        for index, item in enumerate(content.get("blocks", [])):
            block_id = hashlib.sha256(f"{version_id}:block:{index}".encode()).hexdigest()
            article_number = item.get("article_number")
            article_key = article_number or "__unattributed__"
            article_id = hashlib.sha256(f"{version_id}:article:{article_key}".encode()).hexdigest()
            tx.run("""
            MATCH (v:DocumentVersion {versionId:$versionId})
            FOREACH (_ IN CASE WHEN $articleId IS NULL THEN [] ELSE [1] END |
                MERGE (a:Article {articleId:$articleId})
                ON CREATE SET a.numberRaw=$articleNumber,a.isUnattributed=$isUnattributed
                MERGE (v)-[:HAS_ARTICLE]->(a))
            MERGE (b:ContentBlock {blockId:$blockId})
            SET b.ordinal=$ordinal,b.kind=$kind,b.label=$label,b.text=$text,b.pageStart=$page,b.bbox=$bbox
            MERGE (v)-[:HAS_BLOCK]->(b)
            FOREACH (_ IN CASE WHEN $articleId IS NULL THEN [] ELSE [1] END |
                MERGE (a:Article {articleId:$articleId}) MERGE (a)-[:HAS_BLOCK]->(b))
            """, versionId=version_id, blockId=block_id, ordinal=index, kind=item.get("kind", "text"),
                 label=item.get("label"), text=item.get("text", ""), page=item.get("page"), bbox=item.get("bbox"),
                 articleId=article_id, articleNumber=article_number, isUnattributed=article_number is None)
        for ti, table in enumerate(content.get("tables", [])):
            table_id = hashlib.sha256(f"{version_id}:table:{ti}".encode()).hexdigest()
            tx.run("""
            MATCH (v:DocumentVersion {versionId:$versionId})
            MERGE (t:Table {tableId:$tableId})
            SET t.tableType=$tableType,t.page=$page,t.bbox=$bbox,t.source=$source,t.columns=$columns,
                t.columnHeaderPathsJson=$columnHeaderPathsJson,
                t.rawCellsJson=$rawCellsJson,t.doclingRowsJson=$doclingRowsJson,t.qwenOutputJson=$qwenOutputJson,
                t.vlmOutputJson=$qwenOutputJson,
                t.articleNumber=$articleNumber,t.extractionModel=$extractionModel,
                t.reviewRequired=$reviewRequired,t.reviewReasonsJson=$reviewReasonsJson,t.qualityStatus=$qualityStatus
            MERGE (v)-[:HAS_TABLE]->(t)
            FOREACH (_ IN CASE WHEN $articleId IS NULL THEN [] ELSE [1] END |
                MERGE (a:Article {articleId:$articleId})
                ON CREATE SET a.numberRaw=$articleNumber,a.isUnattributed=($articleNumber IS NULL)
                MERGE (a)-[:HAS_TABLE]->(t))
            """, versionId=version_id, tableId=table_id, tableType=table.get("table_type", "unknown"),
                 page=table.get("page"), bbox=table.get("bbox"), source=table.get("source", "docling"),
                 columns=table.get("columns", []), columnHeaderPathsJson=json.dumps(table.get("column_header_paths", []), ensure_ascii=False),
                 rawCellsJson=json.dumps(table.get("raw_cells", []), ensure_ascii=False),
                 doclingRowsJson=json.dumps(table.get("docling_rows", []), ensure_ascii=False),
                 qwenOutputJson=json.dumps(table.get("qwen_extraction", {}), ensure_ascii=False),
                 extractionModel=table.get("extraction_model", "gemini-3.5-flash"),
                 articleNumber=table.get("article_number"), reviewRequired=bool(table.get("review_required")),
                 reviewReasonsJson=json.dumps(table.get("review_reasons", []), ensure_ascii=False),
                 qualityStatus="REVIEW_REQUIRED" if table.get("review_required") else "EXTRACTED",
                 articleId=hashlib.sha256(f"{version_id}:article:{table.get('article_number') or '__unattributed__'}".encode()).hexdigest())
            rows = table.get("rows", [])
            for ri, row in enumerate(rows):
                cells = row if isinstance(row, list) else row.get("cells", [])
                row_id = hashlib.sha256(f"{table_id}:row:{ri}".encode()).hexdigest()
                cell_texts = [x.get("text") if isinstance(x, dict) else x for x in cells]
                row_index = row.get("row_index", ri) if isinstance(row, dict) else ri
                row_role = row.get("role", "data") if isinstance(row, dict) else "data"
                row_source = "VERTEX_AI_VLM" if table.get("source") in {"docling+qwen_vlm", "docling+vertex_vlm"} else "DOCLING"
                tx.run("""
                MATCH (t:Table {tableId:$tableId})
                MERGE (r:TableRow {rowId:$rowId}) SET r.rowIndex=$rowIndex,r.rowRole=$rowRole,
                    r.text=$text,r.normalizedText=$text,r.page=$page,r.source=$source
                MERGE (t)-[:HAS_ROW]->(r)
                """, tableId=table_id, rowId=row_id, rowIndex=row_index, rowRole=row_role,
                     source=row_source, page=table.get("page"),
                     text=" | ".join(str(x) if x is not None else "" for x in cell_texts))
                for ci, cell in enumerate(cells):
                    cell_id = hashlib.sha256(f"{row_id}:cell:{ci}".encode()).hexdigest()
                    cell_data = cell if isinstance(cell, dict) else {"text": cell}
                    tx.run("""
                    MATCH (r:TableRow {rowId:$rowId}) MERGE (c:TableCell {cellId:$cellId})
                    SET c.rowIndex=$ri,c.columnIndex=$ci,c.text=$text,c.rowSpan=$rowSpan,c.colSpan=$colSpan,
                        c.isColumnHeader=$isColumnHeader,c.isRowHeader=$isRowHeader,c.bbox=$bbox,
                        c.cellRole=$cellRole,c.confidence=$confidence,c.doclingCellIndices=$doclingCellIndices
                    MERGE (r)-[:HAS_CELL]->(c)
                    """, rowId=row_id, cellId=cell_id, ri=ri, ci=ci,
                         text=str(cell_data.get("text")) if cell_data.get("text") is not None else None,
                         rowSpan=cell_data.get("row_span", 1), colSpan=cell_data.get("col_span", 1),
                         isColumnHeader=cell_data.get("column_header", False), isRowHeader=cell_data.get("row_header", False),
                         bbox=cell_data.get("bbox"), cellRole=cell_data.get("role", "data"),
                         confidence=cell_data.get("confidence"), doclingCellIndices=cell_data.get("docling_cell_indices", []))
            # Only create curricular entities when the table has explicit code/name headers
            # and each value is present in the source row. Unmatched prerequisites remain
            # referenced-only course nodes, never silently populated with guessed metadata.
            table_type = str(table.get("table_type", "")).casefold()
            headers = [str(value or "").casefold() for value in table.get("columns", [])]
            if table_type == "curriculum_grid" and plan_name:
                code_col = next((i for i, h in enumerate(headers) if re.search(r"c[oó]digo|sigla", h)), None)
                name_col = next((i for i, h in enumerate(headers) if re.search(r"nombre|asignatura|curso", h) and not re.search(r"c[oó]digo|sigla", h)), None)
                credits_col = next((i for i, h in enumerate(headers) if re.search(r"sct|cr[eé]dito", h)), None)
                semester_col = next((i for i, h in enumerate(headers) if re.search(r"semestre|nivel", h)), None)
                prereq_col = next((i for i, h in enumerate(headers) if re.search(r"prerrequisito|requisito", h)), None)
                if code_col is not None and name_col is not None:
                    career = str(meta.get("career_id") or "unknown")
                    stable_plan_id = str(meta.get("plan_id") or hashlib.sha256((career + str(plan_name)).encode()).hexdigest())
                    tx.run("MERGE (p:StudyPlan {planId:$planId}) ON CREATE SET p.name=$name,p.careerId=$career",
                           planId=stable_plan_id, name=str(plan_name), career=career)
                    for row_index, row in enumerate(rows):
                        row_cells = row if isinstance(row, list) else row.get("cells", [])
                        values_by_col = {
                            (int(cell.get("column_index", idx)) if isinstance(cell, dict) else idx):
                                (str(cell.get("text") or "").strip() if isinstance(cell, dict) else str(cell or "").strip())
                            for idx, cell in enumerate(row_cells)
                        }
                        code = values_by_col.get(code_col, "").upper()
                        course_name = values_by_col.get(name_col, "")
                        if not re.fullmatch(r"[A-ZÁÉÍÓÚÑ]{2,10}[- ]?\d{2,5}[A-Z]?", code) or not course_name:
                            continue
                        normalized_code = re.sub(r"\s+", "", code)
                        course_id = hashlib.sha256(f"{career}:{stable_plan_id}:{normalized_code}".encode()).hexdigest()
                        credits_raw = values_by_col.get(credits_col, "") if credits_col is not None else ""
                        credit_match = re.search(r"\d+(?:[.,]\d+)?", credits_raw)
                        credits = float(credit_match.group().replace(",", ".")) if credit_match else None
                        semester = values_by_col.get(semester_col, "") if semester_col is not None else ""
                        tx.run("""
                        MATCH (p:StudyPlan {planId:$planId})
                        MERGE (c:Course {courseId:$courseId})
                        SET c.code=$code,c.name=$name,c.creditsSct=$credits,c.semesterRaw=$semester,
                            c.status='EXTRACTED',c.sourceVersionId=$versionId
                        MERGE (p)-[:HAS_COURSE]->(c)
                        """, planId=stable_plan_id, courseId=course_id, code=normalized_code,
                             name=course_name, credits=credits, semester=semester, versionId=version_id)
                        tx.run("""
                        MATCH (c:Course {courseId:$courseId}),(r:TableRow {rowId:$rowId})
                        MERGE (c)-[:EVIDENCED_BY]->(r)
                        """, courseId=course_id, rowId=row_id)
                        for evidence_column, field_name in ((code_col, "code"), (name_col, "name"), (credits_col, "credits")):
                            if evidence_column is None or evidence_column not in values_by_col:
                                continue
                            evidence_cell_id = hashlib.sha256(f"{row_id}:cell:{evidence_column}".encode()).hexdigest()
                            tx.run("""
                            MATCH (c:Course {courseId:$courseId}),(cell:TableCell {cellId:$cellId})
                            MERGE (c)-[e:SUPPORTED_BY_CELL]->(cell)
                            SET e.field=$field
                            """, courseId=course_id, cellId=evidence_cell_id, field=field_name)
                        if prereq_col is not None:
                            prereq_text = values_by_col.get(prereq_col, "")
                            for prerequisite in re.findall(r"[A-ZÁÉÍÓÚÑ]{2,10}[- ]?\d{2,5}[A-Z]?", prereq_text.upper()):
                                prerequisite_code = re.sub(r"\s+", "", prerequisite)
                                prerequisite_id = hashlib.sha256(f"{career}:{stable_plan_id}:{prerequisite_code}".encode()).hexdigest()
                                tx.run("""
                                MATCH (c:Course {courseId:$courseId})
                                MERGE (required:Course {courseId:$requiredId})
                                ON CREATE SET required.code=$requiredCode,required.status='REFERENCED_ONLY'
                                MERGE (c)-[:REQUIRES]->(required)
                                """, courseId=course_id, requiredId=prerequisite_id, requiredCode=prerequisite_code)
        # Store extracted metadata as assertions with their original quote and source location.
        for field, value in meta.items():
            evidence = manifest.get("evidence", {}).get(field)
            if evidence is None and field in {"resolution_number_raw", "resolution_number_normalized"}:
                evidence = manifest.get("evidence", {}).get("resolution_number")
            if value in (None, [], "") or not isinstance(evidence, dict) or not evidence.get("quote"):
                continue
            quote = str(evidence["quote"])
            assertion_id = hashlib.sha256((version_id + field + json.dumps(value, ensure_ascii=False, sort_keys=True) + quote).encode()).hexdigest()
            known_from = (manifest.get("review", {}).get("human_review", {}).get("reviewed_at")
                          or manifest.get("extraction", {}).get("created_at") or _now())
            tx.run("""
            MATCH (v:DocumentVersion {versionId:$versionId})
            MERGE (a:Assertion {assertionId:$assertionId})
            SET a.subjectJson=$subjectJson,a.predicate=$predicate,a.valueJson=$valueJson,a.evidenceQuote=$quote,
                a.evidencePage=$page,a.evidenceBbox=$bbox,a.confidence=$confidence,
                a.validFrom=$validFrom,a.validTo=$validTo,a.knownFrom=$knownFrom,
                a.datePrecision=$datePrecision,a.knownTo=null,a.reviewStatus=$reviewStatus
            MERGE (v)-[:HAS_ASSERTION]->(a)
            WITH v,a
            OPTIONAL MATCH (b:ContentBlock {pageStart:$page})
            WHERE toLower(coalesce(b.text,'')) CONTAINS toLower($quote)
            WITH v,a,head(collect(b)) AS block
            OPTIONAL MATCH (r:TableRow {page:$page})
            WHERE toLower(coalesce(r.text,'')) CONTAINS toLower($quote)
            WITH v,a,block,head(collect(r)) AS row
            FOREACH (_ IN CASE WHEN block IS NULL THEN [] ELSE [1] END |
                MERGE (a)-[:SUPPORTED_BY]->(block))
            FOREACH (_ IN CASE WHEN row IS NULL THEN [] ELSE [1] END |
                MERGE (a)-[:SUPPORTED_BY]->(row))
            FOREACH (_ IN CASE WHEN block IS NULL AND row IS NULL THEN [1] ELSE [] END |
                MERGE (e:EvidenceAnchor {anchorId:$anchorId})
                SET e.quote=$quote,e.page=$page,e.bbox=$bbox,e.sourceVersionId=$versionId
                MERGE (a)-[:SUPPORTED_BY]->(e))
            """, versionId=version_id, assertionId=assertion_id, subjectJson=json.dumps(doc_id), predicate=field,
                 valueJson=json.dumps(value, ensure_ascii=False), quote=quote, page=evidence.get("page"),
                 bbox=evidence.get("bbox"), confidence=evidence.get("confidence"),
                 validFrom=meta.get("legal_valid_from"), validTo=meta.get("legal_valid_to"),
                 datePrecision=meta.get("date_precision", "unknown"),
                 knownFrom=known_from,
                 reviewStatus="HUMAN_APPROVED" if manifest.get("review", {}).get("human_review") else "AUTO_APPROVED",
                 anchorId=hashlib.sha256((version_id + field + quote + str(evidence.get("page"))).encode()).hexdigest())
            supersede_prior_assertions(assertion_id, field, known_from)

        for assertion in manifest.get("assertions", []):
            if not isinstance(assertion, dict):
                continue
            predicate = str(assertion.get("predicate", "")).upper()
            proof = assertion.get("evidence") or {}
            quote = str(proof.get("quote") or "")
            if predicate not in ALLOWED_ASSERTION_PREDICATES or not quote:
                continue
            assertion_id = hashlib.sha256((version_id + json.dumps(assertion, ensure_ascii=False, sort_keys=True)).encode()).hexdigest()
            known_from = manifest.get("review", {}).get("human_review", {}).get("reviewed_at") or manifest.get("extraction", {}).get("created_at") or _now()
            subject_json = json.dumps(assertion.get("subject"), ensure_ascii=False, sort_keys=True)
            tx.run("""
            MATCH (v:DocumentVersion {versionId:$versionId})
            MERGE (a:Assertion {assertionId:$assertionId})
            SET a.subjectJson=$subject,a.predicate=$predicate,a.objectJson=$object,a.valueJson=$value,
                a.evidenceQuote=$quote,a.evidencePage=$page,a.evidenceBbox=$bbox,
                a.confidence=$confidence,a.validFrom=$validFrom,a.validTo=$validTo,
                a.knownFrom=$knownFrom,a.knownTo=null,a.datePrecision=$datePrecision,
                a.reviewStatus=$reviewStatus
            MERGE (v)-[:HAS_ASSERTION]->(a)
            WITH v,a
            OPTIONAL MATCH (b:ContentBlock {pageStart:$page})
            WHERE toLower(coalesce(b.text,'')) CONTAINS toLower($quote)
            WITH v,a,head(collect(b)) AS block
            OPTIONAL MATCH (r:TableRow {page:$page})
            WHERE toLower(coalesce(r.text,'')) CONTAINS toLower($quote)
            WITH v,a,block,head(collect(r)) AS row
            FOREACH (_ IN CASE WHEN block IS NULL THEN [] ELSE [1] END | MERGE (a)-[:SUPPORTED_BY]->(block))
            FOREACH (_ IN CASE WHEN row IS NULL THEN [] ELSE [1] END | MERGE (a)-[:SUPPORTED_BY]->(row))
            FOREACH (_ IN CASE WHEN block IS NULL AND row IS NULL THEN [1] ELSE [] END |
                MERGE (e:EvidenceAnchor {anchorId:$anchorId})
                SET e.quote=$quote,e.page=$page,e.bbox=$bbox,e.sourceVersionId=$versionId
                MERGE (a)-[:SUPPORTED_BY]->(e))
            """, versionId=version_id, assertionId=assertion_id,
                 subject=json.dumps(assertion.get("subject"), ensure_ascii=False), predicate=predicate,
                 object=json.dumps(assertion.get("object"), ensure_ascii=False),
                 value=json.dumps(assertion.get("value"), ensure_ascii=False), quote=quote,
                 page=proof.get("page"), bbox=proof.get("bbox"), confidence=assertion.get("confidence"),
                 validFrom=assertion.get("valid_from"), validTo=assertion.get("valid_to"),
                 knownFrom=known_from,
                 datePrecision=assertion.get("date_precision", "unknown"),
                 reviewStatus="HUMAN_APPROVED" if manifest.get("review", {}).get("human_review") else "AUTO_APPROVED",
                 anchorId=hashlib.sha256((version_id + assertion_id + quote + str(proof.get("page"))).encode()).hexdigest())
            supersede_prior_assertions(assertion_id, predicate, known_from, subject_json)
            if predicate == "HAS_EGRESS_RULE":
                rule_value = assertion.get("value") if assertion.get("value") is not None else assertion.get("object")
                rule_id = hashlib.sha256((version_id + subject_json + json.dumps(rule_value, ensure_ascii=False, sort_keys=True) + quote).encode()).hexdigest()
                tx.run("""
                MATCH (v:DocumentVersion {versionId:$versionId}),(a:Assertion {assertionId:$assertionId})
                MERGE (rule:EgressRule {ruleId:$ruleId})
                SET rule.subjectJson=$subject,rule.textJson=$value,rule.validFrom=$validFrom,
                    rule.validTo=$validTo,rule.knownFrom=$knownFrom,rule.knownTo=null,
                    rule.datePrecision=$datePrecision,rule.sourceVersionId=$versionId
                MERGE (v)-[:HAS_EGRESS_RULE]->(rule)
                MERGE (a)-[:ASSERTS_RULE]->(rule)
                """, versionId=version_id, assertionId=assertion_id, ruleId=rule_id,
                     subject=subject_json, value=json.dumps(rule_value, ensure_ascii=False),
                     validFrom=assertion.get("valid_from"), validTo=assertion.get("valid_to"),
                     knownFrom=known_from, datePrecision=assertion.get("date_precision", "unknown"))

        if plan_name:
            plan_id = str(meta.get("plan_id") or hashlib.sha256((str(meta.get("career_id")) + str(plan_name)).encode()).hexdigest())
            tx.run("""
            MATCH (v:DocumentVersion {versionId:$versionId})
            MERGE (p:StudyPlan {planId:$planId}) SET p.name=$name,p.careerId=$careerId
            MERGE (v)-[:DEFINES_PLAN]->(p)
            """, versionId=version_id, planId=plan_id, name=str(plan_name), careerId=meta.get("career_id"))
            for cohort in meta.get("applies_to_cohorts", []) or []:
                if isinstance(cohort, dict):
                    start, end = cohort.get("from"), cohort.get("to")
                else:
                    match = re.fullmatch(r"(\d{6})(?:\s*[-–]\s*(\d{6}))?", str(cohort))
                    start, end = (match.group(1), match.group(2)) if match else (None, None)
                if not start or not re.fullmatch(r"\d{6}", str(start)) or (end and not re.fullmatch(r"\d{6}", str(end))):
                    continue
                plan_version_id = hashlib.sha256((version_id + plan_id + str(start) + str(end)).encode()).hexdigest()
                tx.run("""
                MATCH (p:StudyPlan {planId:$planId}),(v:DocumentVersion {versionId:$versionId})
                MERGE (pv:PlanVersion {planVersionId:$planVersionId})
                SET pv.cohortStart=$start,pv.cohortEnd=$end,pv.knownFrom=$knownFrom
                MERGE (p)-[:HAS_VERSION]->(pv) MERGE (pv)-[:DEFINED_BY]->(v)
                """, planId=plan_id, versionId=version_id, planVersionId=plan_version_id,
                     start=str(start), end=str(end) if end else None, knownFrom=_now())

    with driver.session() as session:
        session.execute_write(tx_work)


def qwen_metadata_prompt(extraction: dict[str, Any], legacy: dict[str, Any] | None = None) -> str:
    """Prompt contract for the intermediate Qwen metadata agent."""
    page_blocks = []
    chars = 0
    for block in extraction.get("blocks", []):
        item = {"page": block.get("page"), "article_number": block.get("article_number"),
                "label": block.get("label"), "text": block.get("text", "")}
        size = len(str(item["text"]))
        if chars + size > 26000:
            break
        page_blocks.append(item)
        chars += size
    tables = []
    table_chars = 0
    for table in extraction.get("tables", []):
        item = {k: table.get(k) for k in ("table_index", "table_type", "page", "article_number", "columns", "rows")}
        rendered = json.dumps(item, ensure_ascii=False)
        if table_chars + len(rendered) > 16000:
            break
        tables.append(item)
        table_chars += len(rendered)
    has_page_text = any(str(block.get("text", "")).strip() for block in extraction.get("blocks", []))
    full_text = "" if has_page_text else str(extraction.get("full_text", ""))
    if len(full_text) > 36000:
        full_text = full_text[:24000] + "\n[... se omite texto intermedio; revisar extracción completa adjunta ...]\n" + full_text[-11000:]
    prompt_evidence = {"full_text": full_text, "page_blocks": page_blocks, "tables": tables,
                       "pages": extraction.get("pages", [])}
    return """Eres un extractor de metadatos para decretos universitarios. Devuelve SOLO JSON válido con
estructura {"metadata":{...},"evidence":{"resolution_number":{"quote":"...","page":1,"bbox":[0,0,0,0],"confidence":0.95},"issue_date":{...}},"metadata_conflicts":[]}.
Para cada campo no nulo en metadata, evidence debe incluir una cita literal,
página (1-based), bbox si está disponible y confianza 0..1. Extrae únicamente lo explícito en la
ventana de páginas recibida; no inventes campos ausentes en esta ventana. Usa el YAML lateral solo
como pista para comparar, nunca como evidencia del PDF. La resolución propia debe venir del encabezado
del acto, no de decretos citados. issue_date es la fecha de emisión/firma del decreto; legal_valid_from
y legal_valid_to son límites expresos de vigencia o aplicabilidad, no cualquier fecha mencionada.
amends/repeals/supersedes deben venir de una disposición operativa, no de Vistos o citas. Si hay
contradicción entre PDF y YAML heredado, prioriza evidencia PDF y registra el conflicto.
Campos sugeridos abiertos:
resolution_number_raw, issue_date, legal_valid_from, legal_valid_to, career_id, career_name,
plan_id, plan_name, act_type, applies_to_cohorts, amends, repeals, supersedes, title.

EXTRACCIÓN DOCULING:
""" + json.dumps(prompt_evidence, ensure_ascii=False) + "\nYAML HEREDADO (solo pista, no autoridad):\n" + json.dumps(legacy or {}, ensure_ascii=False)[:8000]
