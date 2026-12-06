# Arquitectura objetivo de ARDiGA (PoC ICID)

## Alcance y decisiones

El diseño del Capítulo 4 es la fuente de requisitos funcionales. Esta implementación lo aterriza como una PoC para los seis decretos ICID entre 2012 y 2023. MEDI y PSIC quedan fuera del lote y del despliegue inicial.

- Región de cómputo y almacenamiento: `us-central1`.
- Cloud Storage conserva originales y artefactos versionados.
- Eventarc enruta nuevos PDFs ICID a un Cloud Run Service despachador. Consulta y revisión/publicación son Services privados separados, cada uno con identidad distinta.
- Cloud Run Jobs ejecuta Docling/OCR/TableFormer, normalización y staging; es CPU-only en la PoC.
- Vertex AI (`gemini-3.5-flash`) realiza extracción semántica y arbitraje multimodal selectivo; solo tablas anómalas se envían como recorte.
- Neo4j Aura aloja el grafo versionado, full-text y vectores; `text-multilingual-embedding-002` genera vectores de 768 dimensiones.
- Cloud Run Service privado implementa la API HTTP de consultas GraphRAG; otro Service privado lista ingestas y gestiona aprobación/publicación al grafo.

El notebook Colab anterior queda como experimento histórico y no se usa en el runtime desplegado. El sistema no es un servicio de decisión académica: explica evidencia normativa y no certifica cumplimiento individual.

## Flujo documental

```mermaid
flowchart LR
  A[PDF en incoming/ICID] --> B[Eventarc]
  B --> C[Cloud Run: despachador]
  C --> D[Cloud Run Job: ETL por SHA-256]
  D --> E[Docling OCR, layout y tablas]
  E --> F{Tabla anómala?}
  F -- Sí --> G[Vertex AI VLM con recorte y contexto]
  F -- No --> H[Normalización y validación]
  G --> H
  H --> I[Cloud Storage staging]
  I --> J{Revisión humana}
  J --> K[Manifiesto aprobado]
  K --> L[Publicación transaccional Neo4j]
  L --> M[Embeddings e índices]
  N[Pregunta libre] --> O[Cloud Run API / LangGraph]
  O --> P[Recuperación híbrida y temporal]
  P --> L
  P --> Q[Gemini redacta con evidencia]
  Q --> R[Respuesta y citas]
```

## Almacenamiento y estados

Un único bucket regional privado `ardiga-icid-<PROJECT_ID>` usa acceso uniforme, prevención de acceso público y versionado de objetos:

- `incoming/ICID/`: PDFs que activan el flujo.
- `staging/<sha256>/`: extracción Docling, recortes, manifiesto candidato y validación.
- `staging/<sha256>/checkpoints/<etl_version>/`: checkpoints reutilizables por etapa.
- `approved/<sha256>/`: manifiesto con revisión humana.
- `archive/<sha256>/`: copia del PDF original, manifiesto aprobado y evidencia usada en la revisión.

El SHA-256 de bytes identifica la versión; el nombre y número de resolución son metadatos, no identidad. La repetición de eventos no duplica publicación. Los estados son `EXTRACTING`, `REVIEW_REQUIRED`, `APPROVED`, `PUBLISHED` y `FAILED`; no se marca `PUBLISHED` antes del commit Neo4j.

## Extracción, validación y aprobación

Docling conserva bloques con orden, artículo, página y bbox. Las tablas conservan cuadrícula/celdas originales, spans, encabezados, página y bbox. El router visual deriva a Gemini solo tablas con anomalías de estructura o extracción; la respuesta visual se guarda separada de Docling y cada celda nueva debe corresponder a celdas fuente.

El manifiesto se valida con `schemas/manifest.schema.json`. Campos ausentes permanecen nulos; toda afirmación normativa requiere predicado permitido y evidencia literal/página. Las tablas dudosas se preservan para revisión en vez de descartar el resto del documento. La aprobación humana es obligatoria para esta PoC y queda registrada con revisor, fecha y nota.

## Grafo, tiempo y consulta

Neo4j conserva `SourceDocument`, `DocumentVersion`, `Article`, `ContentBlock`, `Table`, `TableRow`, `TableCell`, `StudyPlan`, `PlanVersion`, `Course`, `Assertion`, `EvidenceAnchor` y `ExtractionRun`. El cargador usa IDs deterministas y `MERGE`; cada dato normalizado conserva vínculo a evidencia de documento, fila o celda.

Las afirmaciones representan `validFrom/validTo` (vigencia jurídica) y `knownFrom/knownTo` (tiempo de conocimiento). Cohortes son ordinales `YYYYMM`, no fechas civiles. Una modificación no cierra automáticamente intervalos si la regla afectada o la fecha efectiva no están demostradas. La implementación actual filtra fecha a nivel de versión documental y cohorte mediante `PlanVersion`; hasta que existan afirmaciones granulares validadas, la respuesta debe tratar la aplicabilidad jurídica como no confirmada.

La consulta mantiene texto libre intacto, usa una pista exacta de decreto/fecha/cohorte si se reconoce, recupera full-text y vectores de bloques y filas, y expande afirmaciones y cursos solo mediante relaciones con evidencia. Cypher se parametriza; el texto del usuario nunca se ejecuta como consulta. Gemini redacta únicamente a partir de evidencia recuperada. Respuestas incluyen decreto, artículo, página y cita literal; falta de evidencia produce abstención.

## Despliegue y ejecución

El procedimiento reproducible, comandos, IAM, carga inicial de los seis PDFs, aprobación y operaciones se documenta en [despliegue Google Cloud](../deployment/google-cloud.md). `cloud/deploy.ps1` crea recursos y despliega la PoC desde un proyecto GCP ya creado. `requirements.txt` y `Dockerfile` empaquetan el runtime compartido por Job y Services.

Recursos GCP principales: Cloud Storage, Eventarc, Cloud Run, Cloud Build, Artifact Registry, Vertex AI, Secret Manager, Cloud Logging/Monitoring e IAM. Credenciales Aura se guardan en Secret Manager; las identidades de runtime usan service accounts distintas. El bucket y los servicios no permiten acceso anónimo.

## Límites conocidos

- Se requiere crear una instancia Neo4j Aura y cargar sus credenciales; el bootstrap no aprovisiona Aura.
- La revisión es una operación API autenticada en un servicio y una cuenta de servicio separados; no se incluye interfaz gráfica ni edición del manifiesto desde una interfaz.
- La configuración de vigencia es documental mientras no haya aserciones granulares auditadas por artículo/regla.
- El procesamiento de PDF completo es una unidad de checkpoint; se persiste extracción y metadatos por etapa, pero Docling no se reanuda internamente página por página.
- Índices vectoriales y búsqueda dependen de que se ejecute el backfill de embeddings después de publicar.
