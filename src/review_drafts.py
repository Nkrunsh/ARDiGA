"""Safe, value-only edits for human review of canonical ICID manifests."""
from __future__ import annotations

import copy
import re
from typing import Any

from src.ardiga_ingest import normalize_resolution

MAX_REVIEW_CHANGES = 2000

METADATA_EDITABLE_FIELDS = {
    "resolution_number_raw", "resolution_number_normalized", "issue_date",
    "legal_valid_from", "legal_valid_to", "career_id", "career_name",
    "plan_id", "plan_name", "act_type", "applies_to_cohorts", "amends",
    "repeals", "supersedes", "title",
}
ASSERTION_EDITABLE_FIELDS = {
    "subject", "predicate", "object", "value", "valid_from", "valid_to", "date_precision",
}


class InvalidReviewChange(ValueError):
    pass


def manifest_source_text(manifest: dict[str, Any]) -> str:
    parts = [str(manifest.get("content", {}).get("full_text", ""))]
    parts.extend(str(block.get("text", "")) for block in manifest.get("content", {}).get("blocks", []) if isinstance(block, dict))
    for table in manifest.get("content", {}).get("tables", []):
        if isinstance(table, dict):
            for row in table.get("rows", []):
                cells = row.get("cells", []) if isinstance(row, dict) else row
                parts.extend(str(cell.get("text", "") if isinstance(cell, dict) else cell) for cell in cells)
    return "\n".join(parts)


def _pointer_value(root: dict[str, Any], path: str) -> Any:
    current: Any = root
    for raw_part in path[1:].split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if part == "cells" and isinstance(current, list):
            continue
        if part == "text" and not isinstance(current, (dict, list)):
            continue
        current = current[int(part)] if isinstance(current, list) else current[part]
    return current


def verify_review_support(
    original: dict[str, Any], revised: dict[str, Any], audit: list[dict[str, Any]], approval_note: str = "",
) -> list[dict[str, Any]]:
    """Enforce source support for legal assertions, while trusting reviewed table edits.

    Table cells may have been reconstructed from page images and therefore need
    not occur in Docling's text output. Such edits are still limited to existing
    cell values and are attributable through the authenticated review audit.
    """
    original_evidence = original.get("evidence", {})
    resolution_evidence = original_evidence.get("resolution_number") or original_evidence.get("resolution_number_raw")
    quotes = [resolution_evidence] if isinstance(resolution_evidence, dict) else resolution_evidence or []
    quotes = [item.get("quote", "") for item in quotes if isinstance(item, dict)]
    final_resolution = revised.get("metadata", {}).get("resolution_number_normalized")
    source_text = manifest_source_text(original).casefold()
    # A newly selected immutable extraction becomes the evidence baseline. Keep
    # earlier draft history for audit, but validate only edits made after that
    # candidate was selected.
    candidate_selections = [index for index, entry in enumerate(audit) if entry.get("action") == "candidate_selected"]
    active_audit = audit[candidate_selections[-1]:] if candidate_selections else audit
    latest_change: dict[str, Any] = {}
    for entry in active_audit:
        for change in entry.get("changes", []):
            latest_change[change.get("path", "")] = change
    resolution_supported = bool(final_resolution) and any(
        normalize_resolution(quote) == final_resolution and quote.casefold() in source_text
        for quote in quotes if quote
    )
    manual_overrides: list[dict[str, Any]] = []
    if not resolution_supported:
        audited_resolution = latest_change.get("/metadata/resolution_number_normalized")
        correction_reviewer = next((
            entry.get("reviewer") for entry in reversed(active_audit)
            if any(change.get("path") == "/metadata/resolution_number_normalized"
                   and change.get("after") == final_resolution for change in entry.get("changes", []))
        ), None)
        if (not final_resolution or not audited_resolution or audited_resolution.get("after") != final_resolution
                or not isinstance(correction_reviewer, str) or "@" not in correction_reviewer
                or not approval_note.strip()):
            raise ValueError(
                "La resolución corregida no coincide con una cita original verificable. "
                "Para aceptar una corrección humana, guarda el campo en el borrador y agrega una nota de aprobación."
            )
        manual_overrides.append({
            "field": "/metadata/resolution_number_normalized",
            "previous_value": audited_resolution.get("before"),
            "accepted_value": final_resolution,
            "corrected_by": correction_reviewer,
            "reason": approval_note.strip(),
        })
    for path in latest_change:
        if _pointer_value(original, path) == _pointer_value(revised, path):
            continue
        value = _pointer_value(revised, path)
        if path.startswith("/metadata/") and path.rsplit("/", 1)[-1] in {"resolution_number_normalized", "resolution_number_raw"}:
            continue
        # Table corrections are explicit human decisions. Their supporting
        # evidence can be visual (the PDF table image), which is not guaranteed
        # to appear in the immutable OCR text. The editable-path and schema
        # checks still enforce cell shape; draft and approval audit retain the
        # reviewer identity, timestamp, and before/after values.
        if path.startswith("/assertions/"):
            index = int(path.split("/")[2])
            assertion = original.get("assertions", [])[index]
            quote = (assertion.get("evidence") or {}).get("quote", "")
            field = path.rsplit("/", 1)[-1]
            if not quote or quote.casefold() not in source_text:
                raise ValueError(f"La afirmación corregida no queda respaldada por su cita original: {path}")
            if field in {"subject", "object", "value"} and str(value).strip().casefold() not in quote.casefold():
                raise ValueError(f"El valor de la afirmación corregida no aparece en su cita original: {path}")
    return manual_overrides


def _pointer_parts(path: str) -> list[str]:
    if not path.startswith("/"):
        raise InvalidReviewChange("Cada cambio requiere una ruta JSON Pointer absoluta")
    return [part.replace("~1", "/").replace("~0", "~") for part in path[1:].split("/")]


def _list_index(part: str, values: list[Any], label: str) -> int:
    if not re.fullmatch(r"0|[1-9][0-9]*", part):
        raise InvalidReviewChange(f"Índice inválido en {label}")
    index = int(part)
    if index >= len(values):
        raise InvalidReviewChange(f"No existe el elemento {label}/{index}")
    return index


def _same_shape(old: Any, new: Any) -> bool:
    """Edits may change values, but cannot create/remove nested structure."""
    if old is None or new is None:
        return old is None and new is None
    if isinstance(old, dict):
        return isinstance(new, dict) and old.keys() == new.keys() and all(_same_shape(old[key], new[key]) for key in old)
    if isinstance(old, list):
        return isinstance(new, list) and len(old) == len(new) and all(_same_shape(a, b) for a, b in zip(old, new))
    if isinstance(old, bool):
        return isinstance(new, bool)
    if isinstance(old, (int, float)):
        return isinstance(new, (int, float)) and not isinstance(new, bool)
    if isinstance(old, str):
        return isinstance(new, str)
    return type(old) is type(new)


def _valid_cohort_entry(value: Any) -> bool:
    if isinstance(value, str):
        return bool(re.fullmatch(r"\d{6}(?:\s*[-–]\s*\d{6})?", value.strip()))
    if isinstance(value, dict):
        return (
            set(value).issubset({"from", "to"})
            and "from" in value
            and isinstance(value["from"], str)
            and re.fullmatch(r"\d{6}", value["from"]) is not None
            and (value.get("to") is None or (
                isinstance(value["to"], str) and re.fullmatch(r"\d{6}", value["to"]) is not None
            ))
        )
    return False


def _resolve_editable_target(manifest: dict[str, Any], parts: list[str]) -> tuple[Any, str | int]:
    if len(parts) == 2 and parts[0] == "metadata" and parts[1] in METADATA_EDITABLE_FIELDS:
        target = manifest.get("metadata")
        if isinstance(target, dict) and parts[1] in target:
            return target, parts[1]
    if len(parts) == 3 and parts[0] == "assertions" and parts[2] in ASSERTION_EDITABLE_FIELDS:
        assertions = manifest.get("assertions")
        if isinstance(assertions, list):
            index = _list_index(parts[1], assertions, "assertions")
            target = assertions[index]
            if isinstance(target, dict) and parts[2] in target:
                return target, parts[2]
    if len(parts) == 8 and parts[0] == "content" and parts[1] == "tables" and parts[3] == "rows" and parts[5] == "cells" and parts[7] == "text":
        tables = manifest.get("content", {}).get("tables")
        if isinstance(tables, list):
            table_index = _list_index(parts[2], tables, "content/tables")
            table = tables[table_index]
            rows = table.get("rows") if isinstance(table, dict) else None
            if isinstance(rows, list):
                row_index = _list_index(parts[4], rows, "table/rows")
                row = rows[row_index]
                cells = row.get("cells") if isinstance(row, dict) else row
                if isinstance(cells, list):
                    cell_index = _list_index(parts[6], cells, "row/cells")
                    cell = cells[cell_index]
                    if isinstance(cell, dict) and "text" in cell:
                        return cell, "text"
                    if isinstance(cell, str):
                        return cells, cell_index
    raise InvalidReviewChange("La ruta apunta a evidencia, estructura no editable o un valor inexistente")


def apply_review_changes(manifest: dict[str, Any], changes: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if not changes:
        raise InvalidReviewChange("Indica al menos un valor para guardar")
    if len(changes) > MAX_REVIEW_CHANGES:
        raise InvalidReviewChange(f"Una revisión no puede incluir más de {MAX_REVIEW_CHANGES} cambios")
    updated = copy.deepcopy(manifest)
    audit_changes: list[dict[str, Any]] = []
    seen: set[str] = set()
    for change in changes:
        if not isinstance(change, dict) or set(change) != {"path", "value"} or not isinstance(change["path"], str):
            raise InvalidReviewChange("Cada cambio debe contener solo path y value")
        path = change["path"]
        if path in seen:
            raise InvalidReviewChange(f"La ruta aparece más de una vez: {path}")
        seen.add(path)
        target, key = _resolve_editable_target(updated, _pointer_parts(path))
        old_value = target[key]
        new_value = change["value"]
        if path == "/metadata/applies_to_cohorts":
            if (not isinstance(old_value, list) or not isinstance(new_value, list)
                    or len(new_value) > 100 or not all(_valid_cohort_entry(item) for item in new_value)):
                raise InvalidReviewChange(
                    "Cohortes aplicables debe ser una lista JSON con valores YYYYMM o rangos YYYYMM-YYYYMM"
                )
        elif not _same_shape(old_value, new_value):
            raise InvalidReviewChange(f"El cambio debe conservar el tipo y la estructura existentes: {path}")
        target[key] = copy.deepcopy(new_value)
        audit_changes.append({"path": path, "before": copy.deepcopy(old_value), "after": copy.deepcopy(new_value)})
    return updated, audit_changes
