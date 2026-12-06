"""Authenticated Cloud Run API for human review and ICID GraphRAG queries."""
from __future__ import annotations

import os
import re
import logging
import json
from functools import lru_cache
from typing import Any, TypedDict

from fastapi import FastAPI, HTTPException
from google import genai
from google.genai import types
from neo4j import GraphDatabase
from pydantic import BaseModel, Field
from langgraph.graph import END, StateGraph
from src.query_helpers import escape_lucene_query

from src.ardiga_cloud import (
    GEMINI_MODEL,
    EMBEDDING_LOCATION,
    VERTEX_LOCATION,
    NEO4J_PASSWORD,
    NEO4J_URI,
    NEO4J_USERNAME,
    REGION,
    vertex_client,
)

app = FastAPI(title="ARDiGA ICID API", version="0.1.0")
logger = logging.getLogger(__name__)
PILOT_SOURCE_FILENAMES = tuple(
    filename.strip()
    for filename in os.getenv(
        "ARDIGA_PILOT_SOURCE_FILES",
        "ICID_2012-2.pdf;ICID_2016-119.pdf;ICID_2016-128.pdf;ICID_2019-69.pdf;ICID_2019-106.pdf;ICID_2023-70.pdf",
    ).split(";")
    if filename.strip()
)


class AskRequest(BaseModel):
    query: str = Field(min_length=3, max_length=6000)
    top_k: int = Field(default=8, ge=1, le=20)


def _driver():
    if not NEO4J_URI or not NEO4J_PASSWORD:
        raise RuntimeError("Neo4j no está configurado")
    return GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USERNAME, NEO4J_PASSWORD))


@lru_cache(maxsize=4)
def _vertex_client(location: str):
    """Keep the SDK transport alive across requests in this Cloud Run process."""
    return vertex_client(location)


def _temporal_date(query: str) -> str | None:
    match = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", query)
    return match.group(1) if match else None


def _resolution_hint(query: str) -> str | None:
    match = re.search(r"\b(\d+(?:-BIS(?:-[A-Z])?)?\s*/\s*\d{4})\b", query, re.I)
    return re.sub(r"\s*/\s*", "/", match.group(1)).upper() if match else None


def _cohort_hint(query: str) -> str | None:
    match = re.search(r"\b(20\d{2}(?:0[1-9]|1[0-2]))\b", query)
    return match.group(1) if match else None


def _embed_query(client: genai.Client, query: str) -> list[float]:
    model = os.getenv("EMBEDDING_MODEL", "text-multilingual-embedding-002")
    response = client.models.embed_content(
        model=model,
        contents=query,
        config=types.EmbedContentConfig(task_type="RETRIEVAL_QUERY", output_dimensionality=768),
    )
    return response.embeddings[0].values


def retrieve_evidence(query: str, top_k: int) -> list[dict[str, Any]]:
    client = _vertex_client(EMBEDDING_LOCATION)
    vector = _embed_query(client, query)
    exact_resolution = _resolution_hint(query)
    as_of = _temporal_date(query)
    cohort = _cohort_hint(query)
    evidence: dict[str, dict[str, Any]] = {}
    vector_error: Exception | None = None
    fulltext_error: Exception | None = None
    with _driver() as driver:
        with driver.session() as session:
            try:
                rows = session.run(
                    "CALL db.index.vector.queryNodes('content_block_embedding',$top_k,$embedding) "
                    "YIELD node,score "
                    "MATCH (v:DocumentVersion)-[:HAS_BLOCK]->(node) "
                    "MATCH (d:SourceDocument)-[:HAS_VERSION]->(v) "
                    "OPTIONAL MATCH (v)-[:HAS_ARTICLE]->(a:Article)-[:HAS_BLOCK]->(node) "
                    "WHERE ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidFrom IS NULL OR toString(v.legalValidFrom) <= $asOf) "
                    "AND ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidTo IS NULL OR toString(v.legalValidTo) > $asOf) "
                    "AND ($cohort IS NULL OR EXISTS { MATCH (:StudyPlan)-[:HAS_VERSION]->(pv:PlanVersion)-[:DEFINED_BY]->(v) "
                    "WHERE pv.cohortStart <= $cohort AND (pv.cohortEnd IS NULL OR pv.cohortEnd >= $cohort) }) "
                    "AND ($resolution IS NULL OR d.resolutionNumberNormalized=$resolution) "
                    "AND v.sourceFilename IN $source_filenames "
                    "RETURN node.blockId AS id,node.text AS text,node.pageStart AS page,a.numberRaw AS article, "
                    "v.sourceFilename AS sourceFilename, "
                    "d.documentId AS documentId,d.resolutionNumberNormalized AS decree, v.legalValidFrom AS validFrom, "
                    "v.legalValidTo AS validTo,v.datePrecision AS datePrecision,score "
                    "ORDER BY score DESC LIMIT $top_k",
                    top_k=top_k, embedding=vector, asOf=as_of, cohort=cohort, resolution=exact_resolution,
                    source_filenames=PILOT_SOURCE_FILENAMES,
                )
                for row in rows:
                    item = dict(row)
                    evidence[item["id"]] = item
            except Exception as exc:
                # The index may not exist during first deployment; full-text remains usable.
                vector_error = exc
            fulltext_query = exact_resolution or query
            try:
                rows = session.run(
                    "CALL db.index.fulltext.queryNodes('content_text',$search_query) YIELD node,score "
                    "MATCH (v:DocumentVersion)-[:HAS_BLOCK]->(node) "
                    "MATCH (d:SourceDocument)-[:HAS_VERSION]->(v) "
                    "OPTIONAL MATCH (v)-[:HAS_ARTICLE]->(a:Article)-[:HAS_BLOCK]->(node) "
                    "WHERE ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidFrom IS NULL OR toString(v.legalValidFrom) <= $asOf) "
                    "AND ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidTo IS NULL OR toString(v.legalValidTo) > $asOf) "
                    "AND ($cohort IS NULL OR EXISTS { MATCH (:StudyPlan)-[:HAS_VERSION]->(pv:PlanVersion)-[:DEFINED_BY]->(v) "
                    "WHERE pv.cohortStart <= $cohort AND (pv.cohortEnd IS NULL OR pv.cohortEnd >= $cohort) }) "
                    "AND ($resolution IS NULL OR d.resolutionNumberNormalized=$resolution) "
                    "AND v.sourceFilename IN $source_filenames "
                    "RETURN node.blockId AS id,node.text AS text,node.pageStart AS page,a.numberRaw AS article, "
                    "v.sourceFilename AS sourceFilename, "
                    "d.documentId AS documentId,d.resolutionNumberNormalized AS decree,v.legalValidFrom AS validFrom, "
                    "v.legalValidTo AS validTo,v.datePrecision AS datePrecision,score "
                    "ORDER BY score DESC LIMIT $top_k",
                    search_query=escape_lucene_query(fulltext_query), top_k=top_k, asOf=as_of, cohort=cohort, resolution=exact_resolution,
                    source_filenames=PILOT_SOURCE_FILENAMES,
                )
                for row in rows:
                    item = dict(row)
                    current = evidence.get(item["id"])
                    if current:
                        current["score"] = max(current.get("score", 0), item.get("score", 0))
                    else:
                        evidence[item["id"]] = item
            except Exception as exc:
                fulltext_error = exc
            # Curriculum facts are indexed as rows as well as prose blocks.
            # Keep the same temporal/cohort/resolution gates before returning either source.
            try:
                rows = session.run(
                    "CALL db.index.vector.queryNodes('table_row_embedding',$top_k,$embedding) "
                    "YIELD node,score MATCH (t:Table)-[:HAS_ROW]->(node) "
                    "MATCH (v:DocumentVersion)-[:HAS_TABLE]->(t) "
                    "MATCH (d:SourceDocument)-[:HAS_VERSION]->(v) "
                    "OPTIONAL MATCH (a:Article)-[:HAS_TABLE]->(t) "
                    "WHERE ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidFrom IS NULL OR toString(v.legalValidFrom) <= $asOf) "
                    "AND ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidTo IS NULL OR toString(v.legalValidTo) > $asOf) "
                    "AND ($cohort IS NULL OR EXISTS { MATCH (:StudyPlan)-[:HAS_VERSION]->(pv:PlanVersion)-[:DEFINED_BY]->(v) "
                    "WHERE pv.cohortStart <= $cohort AND (pv.cohortEnd IS NULL OR pv.cohortEnd >= $cohort) }) "
                    "AND ($resolution IS NULL OR d.resolutionNumberNormalized=$resolution) "
                    "AND v.sourceFilename IN $source_filenames "
                    "RETURN node.rowId AS id,node.text AS text,node.page AS page,a.numberRaw AS article, "
                    "v.sourceFilename AS sourceFilename, "
                    "d.documentId AS documentId,d.resolutionNumberNormalized AS decree,v.legalValidFrom AS validFrom, "
                    "v.legalValidTo AS validTo,v.datePrecision AS datePrecision,score ORDER BY score DESC LIMIT $top_k",
                    top_k=top_k, embedding=vector, asOf=as_of, cohort=cohort, resolution=exact_resolution,
                    source_filenames=PILOT_SOURCE_FILENAMES,
                )
                for row in rows:
                    item = dict(row)
                    current = evidence.get(item["id"])
                    if current:
                        current["score"] = max(current.get("score", 0), item.get("score", 0))
                    else:
                        evidence[item["id"]] = item
            except Exception as exc:
                vector_error = vector_error or exc
            try:
                rows = session.run(
                    "CALL db.index.fulltext.queryNodes('row_text',$search_query) YIELD node,score "
                    "MATCH (t:Table)-[:HAS_ROW]->(node) MATCH (v:DocumentVersion)-[:HAS_TABLE]->(t) "
                    "MATCH (d:SourceDocument)-[:HAS_VERSION]->(v) OPTIONAL MATCH (a:Article)-[:HAS_TABLE]->(t) "
                    "WHERE ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidFrom IS NULL OR toString(v.legalValidFrom) <= $asOf) "
                    "AND ($asOf IS NULL OR coalesce(v.datePrecision,'unknown') <> 'day' OR v.legalValidTo IS NULL OR toString(v.legalValidTo) > $asOf) "
                    "AND ($cohort IS NULL OR EXISTS { MATCH (:StudyPlan)-[:HAS_VERSION]->(pv:PlanVersion)-[:DEFINED_BY]->(v) "
                    "WHERE pv.cohortStart <= $cohort AND (pv.cohortEnd IS NULL OR pv.cohortEnd >= $cohort) }) "
                    "AND ($resolution IS NULL OR d.resolutionNumberNormalized=$resolution) "
                    "AND v.sourceFilename IN $source_filenames "
                    "RETURN node.rowId AS id,node.text AS text,node.page AS page,a.numberRaw AS article, "
                    "v.sourceFilename AS sourceFilename, "
                    "d.documentId AS documentId,d.resolutionNumberNormalized AS decree,v.legalValidFrom AS validFrom, "
                    "v.legalValidTo AS validTo,v.datePrecision AS datePrecision,score ORDER BY score DESC LIMIT $top_k",
                    search_query=escape_lucene_query(fulltext_query), top_k=top_k, asOf=as_of, cohort=cohort, resolution=exact_resolution,
                    source_filenames=PILOT_SOURCE_FILENAMES,
                )
                for row in rows:
                    item = dict(row)
                    current = evidence.get(item["id"])
                    if current:
                        current["score"] = max(current.get("score", 0), item.get("score", 0))
                    else:
                        evidence[item["id"]] = item
            except Exception as exc:
                fulltext_error = fulltext_error or exc
    if not evidence and vector_error and fulltext_error:
        logger.error(
            "Neo4j hybrid retrieval failed: vector=%s/%s fulltext=%s/%s",
            type(vector_error).__name__, getattr(vector_error, "code", "unknown"),
            type(fulltext_error).__name__, getattr(fulltext_error, "code", "unknown"),
        )
        raise RuntimeError("No se pudo consultar ninguno de los índices Neo4j") from fulltext_error
    ranked = sorted(evidence.values(), key=lambda item: item.get("score") or 0, reverse=True)[:top_k]
    if exact_resolution:
        normalize_resolution = lambda value: re.sub(r"\s*/\s*", "/", str(value or "")).upper()
        exact_matches = [
            item for item in ranked
            if normalize_resolution(item.get("decree")) == exact_resolution
        ]
        if ranked and not exact_matches:
            logger.info("Exact decree filter returned no match for %s", exact_resolution)
        ranked = exact_matches
    if ranked:
        # Expand only the allowed, evidence-linked curriculum and assertion edges.
        with _driver() as driver, driver.session() as session:
            for item in ranked:
                related = session.run(
                    "OPTIONAL MATCH (b:ContentBlock {blockId:$id}) "
                    "OPTIONAL MATCH (row:TableRow {rowId:$id}) "
                    "WITH b,row OPTIONAL MATCH (a1:Assertion)-[:SUPPORTED_BY]->(b) "
                    "WITH row,collect(DISTINCT a1) AS blockAssertions "
                    "OPTIONAL MATCH (course:Course)-[:EVIDENCED_BY]->(row) "
                    "OPTIONAL MATCH (course)-[:REQUIRES]->(required:Course) "
                    "WITH row,blockAssertions,collect(DISTINCT course) AS courses, "
                    "collect(DISTINCT CASE WHEN required IS NULL THEN null ELSE {courseCode:course.code,courseName:course.name,requiredCode:required.code,requiredStatus:required.status} END) AS prerequisites "
                    "OPTIONAL MATCH (table:Table)-[:HAS_ROW]->(row)<-[:SUPPORTED_BY]-(a2:Assertion) "
                    "WITH row,blockAssertions,courses,prerequisites,collect(DISTINCT {predicate:a2.predicate,value:a2.valueJson,quote:a2.evidenceQuote,page:a2.evidencePage,validFrom:a2.validFrom,validTo:a2.validTo,datePrecision:a2.datePrecision}) AS rowAssertions "
                    "CALL { WITH row OPTIONAL MATCH (row)-[:HAS_CELL]->(cell:TableCell) "
                    "RETURN collect(CASE WHEN cell IS NULL THEN null ELSE {cellId:cell.cellId,columnIndex:cell.columnIndex,text:cell.text,bbox:cell.bbox} END) AS cells } "
                    "RETURN [a IN blockAssertions WHERE a IS NOT NULL | {predicate:a.predicate,value:a.valueJson,quote:a.evidenceQuote,page:a.evidencePage,validFrom:a.validFrom,validTo:a.validTo,datePrecision:a.datePrecision}] AS assertions, "
                    "[c IN courses WHERE c IS NOT NULL | {code:c.code,name:c.name,creditsSct:c.creditsSct,semester:c.semesterRaw}] AS courses, "
                    "[p IN prerequisites WHERE p IS NOT NULL] AS prerequisites, "
                    "[fact IN rowAssertions WHERE fact.predicate IS NOT NULL] AS rowAssertions,cells",
                    id=item["id"],
                ).single()
                if related:
                    item["graph_context"] = {
                        "assertions": related["assertions"],
                        "courses": related["courses"],
                        "prerequisites": related["prerequisites"],
                        "row_assertions": related["rowAssertions"],
                        "cells": [cell for cell in related["cells"] if cell is not None],
                    }
    return ranked


class QueryState(TypedDict, total=False):
    query: str
    top_k: int
    evidence: list[dict[str, Any]]
    answer: str
    citations: list[dict[str, Any]]


def _retrieve_node(state: QueryState) -> dict[str, Any]:
    try:
        return {"evidence": retrieve_evidence(state["query"], state.get("top_k", 8))}
    except Exception as exc:
        logger.error("GraphRAG retrieval stage failed: %s", type(exc).__name__)
        raise


def _answer_node(state: QueryState) -> dict[str, Any]:
    evidence = state.get("evidence", [])
    citations = [{key: item.get(key) for key in ("documentId", "sourceFilename", "decree", "article", "page", "validFrom", "validTo", "datePrecision", "text", "graph_context")} for item in evidence]
    if not evidence:
        return {"answer": "No encontré evidencia publicada suficiente para responder esta consulta.", "citations": []}
    answer_evidence: list[dict[str, Any]] = []
    for item in evidence[:10]:
        context = item.get("graph_context") or {}
        compact_context = {
            key: context.get(key, [])
            for key in ("courses", "prerequisites", "assertions", "row_assertions")
        }
        compact_context["cells"] = [
            {"columnIndex": cell.get("columnIndex"), "text": str(cell.get("text") or "")[:350]}
            for cell in context.get("cells", [])[:12]
            if isinstance(cell, dict)
        ]
        answer_evidence.append({
            key: item.get(key)
            for key in ("sourceFilename", "decree", "article", "page", "validFrom", "validTo", "datePrecision", "text")
        } | {"graph_context": compact_context})
    prompt = (
        "Responde en español usando exclusivamente la evidencia JSON entregada. No deduzcas hechos ausentes. "
        "Distingue entre requisito de admisión, requisito para cursar y prerrequisito curricular; no los trates como sinónimos. "
        "Una relación REQUIRES va desde la asignatura que se cursa hacia la asignatura requerida: courseCode=INGE1416 y requiredCode=INGE1409 significa que Inglés II requiere Inglés I. Nunca inviertas esa dirección. "
        "Afirmes un prerrequisito solo si el código de la asignatura preguntada aparece como courseCode en una relación explícita. Si solo aparece como requiredCode, explica que es requisito de la otra asignatura, no al revés. "
        "Si no hay relación explícita para la asignatura preguntada, di que los datos recuperados no confirman un prerrequisito; no lo infieras del nombre, código o semestre. "
        "No atribuyas una asignatura o código al estudiante si no aparecen en una fila/celda citada. "
        "Un año aislado como 2019 no identifica una cohorte YYYYMM ni una fecha de vigencia exacta; explícalo y no asumas 201910. "
        "Si validFrom/validTo son nulos, declara que la vigencia no está confirmada por los datos disponibles. "
        "Si datePrecision no es day, expresa esa precisión limitada y no afirmes un límite diario exacto. "
        "Si la consulta es ambigua, indica qué dato falta; no elijas una interpretación sin decirlo. No certifiques el cumplimiento individual. "
        "Responde en texto plano, sin Markdown ni nombres de claves internas como graph_context. Máximo 5 frases breves; termina cada frase completa. "
        "Incluye referencias breves a decreto, artículo y página.\nPregunta: " + state["query"] +
        "\nEvidencia: " + json.dumps(answer_evidence, ensure_ascii=False, default=str)
    )
    try:
        response = _vertex_client(VERTEX_LOCATION).models.generate_content(
            model=GEMINI_MODEL, contents=prompt,
            config=types.GenerateContentConfig(temperature=0.1, max_output_tokens=2048),
        )
    except Exception as exc:
        diagnostic = str(exc)
        for sensitive in (state.get("query", ""), json.dumps(answer_evidence, ensure_ascii=False, default=str)):
            if sensitive:
                diagnostic = diagnostic.replace(sensitive, "[contenido de consulta/evidencia omitido]")
        logger.exception(
            "Vertex generation failed: type=%s code=%s status=%s message=%s",
            type(exc).__name__, getattr(exc, "code", "unknown"),
            getattr(exc, "status_code", "unknown"), diagnostic[:500],
        )
        raise
    answer = (response.text or "No se pudo generar una respuesta sustentada.").strip()
    candidates = getattr(response, "candidates", None) or []
    finish_reason = getattr(candidates[0], "finish_reason", "unknown") if candidates else "unknown"
    logger.info("Vertex generation completed: finish_reason=%s answer_chars=%d", finish_reason, len(answer))
    terminal_answer = answer.rstrip('"”\')]} ')
    if "graph_context" in answer.casefold() or (terminal_answer and terminal_answer[-1] not in ".!?…"):
        answer = "No pude formular una respuesta completa con la evidencia recuperada. Revisa las citas para consultar el texto fuente o reformula la consulta con el curso, la cohorte y el tipo de requisito concretos."
    return {"answer": answer, "citations": citations}


builder = StateGraph(QueryState)
builder.add_node("retrieve", _retrieve_node)
builder.add_node("answer", _answer_node)
builder.set_entry_point("retrieve")
builder.add_edge("retrieve", "answer")
builder.add_edge("answer", END)
query_graph = builder.compile()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "region": REGION}


@app.post("/ask")
def ask(request: AskRequest) -> dict[str, Any]:
    try:
        result = query_graph.invoke({"query": request.query, "top_k": request.top_k})
        return {"answer": result.get("answer", ""), "citations": result.get("citations", [])}
    except Exception as exc:
        logger.error("GraphRAG query failed: %s", type(exc).__name__)
        raise HTTPException(status_code=503, detail=f"No fue posible consultar el grafo: {type(exc).__name__}") from exc


