// Neo4j 5.x. Los índices vectoriales son opcionales hasta habilitar embeddings.
CREATE CONSTRAINT source_document_id IF NOT EXISTS FOR (n:SourceDocument) REQUIRE n.documentId IS UNIQUE;
CREATE CONSTRAINT document_version_id IF NOT EXISTS FOR (n:DocumentVersion) REQUIRE n.versionId IS UNIQUE;
CREATE CONSTRAINT ingestion_sha IF NOT EXISTS FOR (n:IngestionRecord) REQUIRE n.sha256 IS UNIQUE;
CREATE CONSTRAINT metadata_manifest_id IF NOT EXISTS FOR (n:MetadataManifest) REQUIRE n.manifestId IS UNIQUE;
CREATE CONSTRAINT extraction_run_id IF NOT EXISTS FOR (n:ExtractionRun) REQUIRE n.runId IS UNIQUE;
CREATE CONSTRAINT article_id IF NOT EXISTS FOR (n:Article) REQUIRE n.articleId IS UNIQUE;
CREATE CONSTRAINT content_block_id IF NOT EXISTS FOR (n:ContentBlock) REQUIRE n.blockId IS UNIQUE;
CREATE CONSTRAINT table_id IF NOT EXISTS FOR (n:Table) REQUIRE n.tableId IS UNIQUE;
CREATE CONSTRAINT table_row_id IF NOT EXISTS FOR (n:TableRow) REQUIRE n.rowId IS UNIQUE;
CREATE CONSTRAINT table_cell_id IF NOT EXISTS FOR (n:TableCell) REQUIRE n.cellId IS UNIQUE;
CREATE CONSTRAINT study_plan_id IF NOT EXISTS FOR (n:StudyPlan) REQUIRE n.planId IS UNIQUE;
CREATE CONSTRAINT plan_version_id IF NOT EXISTS FOR (n:PlanVersion) REQUIRE n.planVersionId IS UNIQUE;
CREATE CONSTRAINT course_id IF NOT EXISTS FOR (n:Course) REQUIRE n.courseId IS UNIQUE;
CREATE CONSTRAINT egress_rule_id IF NOT EXISTS FOR (n:EgressRule) REQUIRE n.ruleId IS UNIQUE;
CREATE CONSTRAINT assertion_id IF NOT EXISTS FOR (n:Assertion) REQUIRE n.assertionId IS UNIQUE;
CREATE CONSTRAINT evidence_anchor_id IF NOT EXISTS FOR (n:EvidenceAnchor) REQUIRE n.anchorId IS UNIQUE;

CREATE FULLTEXT INDEX decree_number_fulltext IF NOT EXISTS
FOR (n:SourceDocument) ON EACH [n.resolutionNumberNormalized, n.title];
CREATE FULLTEXT INDEX content_text IF NOT EXISTS
FOR (n:ContentBlock) ON EACH [n.text];
CREATE FULLTEXT INDEX row_text IF NOT EXISTS
FOR (n:TableRow) ON EACH [n.text, n.normalizedText];
CREATE INDEX assertion_valid_from IF NOT EXISTS FOR (n:Assertion) ON (n.validFrom);
CREATE INDEX assertion_known_from IF NOT EXISTS FOR (n:Assertion) ON (n.knownFrom);
CREATE INDEX plan_version_cohort IF NOT EXISTS FOR (n:PlanVersion) ON (n.cohortStart, n.cohortEnd);

// text-multilingual-embedding-002: 768 dimensiones. Crear después del backfill de embeddings.
CREATE VECTOR INDEX content_block_embedding IF NOT EXISTS
FOR (n:ContentBlock) ON (n.embedding)
OPTIONS {indexConfig: {`vector.dimensions`: 768, `vector.similarity_function`: 'cosine'}};
CREATE VECTOR INDEX table_row_embedding IF NOT EXISTS
FOR (n:TableRow) ON (n.embedding)
OPTIONS {indexConfig: {`vector.dimensions`: 768, `vector.similarity_function`: 'cosine'}};
