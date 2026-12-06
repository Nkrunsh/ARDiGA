# Despliegue serverless en Google Cloud (PoC ICID)

## Aplicación local para evaluar consultas ICID

La API `ardiga-api` permanece privada en Cloud Run. Para la evaluación individual se sirve una interfaz local en `http://127.0.0.1:8080`; el navegador solo se comunica con ese servidor local y no recibe credenciales de Google Cloud.

### Prerrequisito de datos

Antes de evaluar recuperación semántica, comprueba que los seis documentos publicados tengan embeddings y que los índices `content_block_embedding`, `table_row_embedding`, `content_text` y `row_text` estén en línea. Si el backfill está pendiente, ejecuta una vez el Job existente:

```powershell
gcloud run jobs execute ardiga-icid-ingest --region us-central1 --project tfm-ardiga-2026 --update-env-vars JOB_MODE=embeddings --wait
```

Este modo es reanudable: procesa solo `ContentBlock` y `TableRow` cuyo `embedding` siga nulo. No vuelve a ingerir documentos ni publica cambios en Neo4j. Comprueba en los logs del Job que ambos conteos terminaron y consulta Neo4j para verificar los nodos con embeddings y el estado `ONLINE` de los índices antes de iniciar la prueba. Si el job falla, corrige el motivo indicado por los logs y vuelve a ejecutarlo; los embeddings ya guardados no se recalculan.

### Arranque local

La identidad activa de gcloud necesita `roles/run.invoker` sobre `ardiga-api` y acceso de red al endpoint público autenticado de Cloud Run. En PowerShell, desde la raíz del proyecto:

```powershell
gcloud auth list
gcloud config set project tfm-ardiga-2026
./cloud/run-local-query.ps1
```

El script inicia un `gcloud run services proxy` local en el puerto 8081 y la aplicación de Python estándar en `127.0.0.1:8080`; no instala las dependencias pesadas del ETL. Al cerrar la aplicación, también cierra el proxy. Si la cuenta activa no es la evaluadora, autentícate con `gcloud auth login` y vuelve a ejecutar el script. La app registra en SQLite local fecha, latencia, resultado, código HTTP y número de citas; no almacena el texto consultado. La base queda en `.ardiga-local/query-metrics.sqlite3` dentro del proyecto y el límite predeterminado es 20 intentos por fecha local. Para cambiarlo:

```powershell
./cloud/run-local-query.ps1 -DailyLimit 20
```

No se debe habilitar acceso anónimo ni exponer el puerto de la app fuera de localhost. El límite local no es un límite de facturación: la API privada aún puede invocarse por otros clientes IAM autorizados.

### Presupuesto y observabilidad

La cuenta de facturación de este proyecto usa CLP. Se creó el presupuesto `ARDiGA PoC ICID - tfm-ardiga-2026 - USD25`, filtrado a este proyecto, por **CLP 25.841 mensuales** (aproximación de US$25 con el dólar observado de CLP 1.033,62 al 30 de noviembre de 2026), con notificaciones al 80% y 100%. La conversión se debe revisar si se reutiliza el presupuesto en otro mes. [Banco Central de Chile: dólar observado](https://si3.bcentral.cl/siete/EN/Siete/Cuadro/CAP_TIPO_CAMBIO/MN_TIPO_CAMBIO4/DOLAR_OBS_ADO?idSerie=F073.TCO.PRE.Z.D). Las alertas notifican consumo, pero no apagan Cloud Run ni bloquean Vertex AI. Mantén escala a cero y revisa el costo de Vertex después del backfill y durante la evaluación. No agregues API Gateway para este piloto.

El enlace **Exportar métricas** descarga un CSV sin el texto de las preguntas. Contiene fecha, latencia, estado HTTP, resultado y cantidad de citas por intento.

### Estado inicial verificado

Al 30 de noviembre de 2026, se completó el backfill: Neo4j informó 884/884 `ContentBlock` y 1.032/1.032 `TableRow` con embeddings, y los índices vectoriales/textuales requeridos estaban `ONLINE`. La API de consulta usa el endpoint global para `gemini-3.5-flash`; mantiene embeddings en `us-central1`. La revisión actual `ardiga-api-00015-45h` está lista y atiende el 100% del tráfico, con invocación privada.

Una consulta sobre el Decreto 69/2019 devolvió citas de `ICID_2019-69.pdf` (páginas 42–43). La consulta exacta sobre Resolución 2/2012 no encontró evidencia y respondió sin citas; se comprobó que no debe sustituirla por evidencia de otro decreto. Esto queda como hallazgo de calidad del grafo/extracción a resolver antes de aceptar la evaluación de consultas exactas sobre 2/2012. No se debe interpretar la respuesta vacía como que el decreto no exista.

El contexto de consulta expone las relaciones curriculares `Course-[:REQUIRES]->Course` solamente cuando se hayan extraído explícitamente. El generador debe distinguir esos prerrequisitos de otros requisitos y no deducirlos del código o nombre de una asignatura. Una referencia a un año (`2019`) tampoco identifica una cohorte específica `YYYYMM`; se debe pedir precisión o declarar ese límite. La interfaz presenta el texto del modelo con formato seguro y no interpreta contenido recibido como HTML.

La revisión `ardiga-api-00015-45h` compacta las celdas incluidas en el prompt, explica el sentido de la relación `REQUIRES`, limita la respuesta y sustituye salidas parciales o con nombres de campos internos por un aviso para revisar las citas. El endpoint local y la ruta de salud fueron verificados después del despliegue. La generación no se volvió a consultar en esta revisión para conservar el cupo de evaluación; la siguiente pregunta del evaluador permitirá confirmar la respuesta final.

### Evaluación funcional

Usa un conjunto manual con consultas de resolución exacta, plan/cohorte `YYYYMM`, vigencia en fecha, contenido de tablas y preguntas ambiguas/no respaldadas. Para cada caso registra si la respuesta es correcta, si las citas apuntan al documento/artículo/página y si el sistema expresa incertidumbre cuando falta evidencia. Compara esos resultados contra los decretos ICID publicados y las citas entregadas; no trates una respuesta sin citas como aceptada.

## Arquitectura desplegada

- Región única: `us-central1`.
- Entrada y artefactos: Cloud Storage, bucket regional `ardiga-icid-<PROJECT_ID>`.
- Disparador: Eventarc sobre objeto finalizado en `incoming/ICID/`.
- ETL: Cloud Run Job `ardiga-icid-ingest`, CPU, un documento por ejecución.
- Despacho: Cloud Run Service privado `ardiga-dispatcher`; Eventarc le permite iniciar el Job.
- Consulta: Cloud Run Service privado `ardiga-api`; publica `/ask` y `/health`.
- Revisión/publicación: Cloud Run Service `ardiga-review`, interfaz y API en mismo origen, protegido con IAP; lista, corrige, audita y publica manifiestos.
- Inferencia: Vertex AI `gemini-3.5-flash` por endpoint global (`VERTEX_LOCATION=global`); embeddings `text-multilingual-embedding-002` en `us-central1`, dimensión 768.
- Grafo: instancia Neo4j Aura Free `tfm-ardiga-neo4j-2`, con URI, usuario y contraseña en Secret Manager (`neo4j_uri`, `neo4j_username`, `neo4j_password`).

Cloud Run Job usa el sistema de archivos local solo como espacio temporal. Los originales y resultados durables se guardan en Storage. El ETL no publica automáticamente: cada versión pasa por `REVIEW_REQUIRED` y se publica tras una aprobación autenticada.

El modelo generativo no está disponible en el endpoint `us-central1` para el proyecto; `VERTEX_LOCATION=us` también produce un hostname inválido en el cliente usado por el servicio. La prueba directa del endpoint oficial confirmó que `gemini-3.5-flash` responde en `global`, por lo que la inferencia generativa usa la ubicación global. Google indica que ese endpoint no garantiza procesamiento en una región específica; si se requiere residencia de datos en Iowa, se debe migrar a un modelo disponible en endpoint regional antes de enviar documentos o preguntas con datos sensibles. Los embeddings permanecen en `us-central1`.

## Preparación única

1. Instalar Google Cloud CLI y autenticar la cuenta que administra el proyecto:

   ```powershell
   gcloud auth login
   gcloud auth application-default login
   ```

2. Crear una instancia Neo4j Aura de prueba y tener a mano URI `neo4j+s://...` y contraseña. La instancia Aura es externa al proyecto GCP.
3. En PowerShell, desde la raíz del repositorio, seleccionar el proyecto y ejecutar:

   ```powershell
   gcloud config set project <ID_PROYECTO_GCP>
   .\cloud\deploy.ps1 -ProjectId <ID_PROYECTO_GCP>
   ```

   El script habilita APIs, configura el bucket regional con acceso uniforme, bloqueo de acceso público y versionado, crea cuentas separadas y sus permisos, prepara Artifact Registry, construye la imagen con `cloud/cloudbuild.yaml`, despliega un Job y tres Services privados, activa IAP en `ardiga-review`, autoriza al agente IAP y concede acceso al revisor indicado. También crea Eventarc y carga exactamente los seis PDFs de `Carreras Decretos/ICID/`.

   Para autorizar otras cuentas Google, pásalas explícitamente:

   ```powershell
   .\cloud\deploy.ps1 -ProjectId <ID_PROYECTO_GCP> -ReviewerEmails revisor1@dominio.cl,revisor2@dominio.cl
   ```

   IAP usa inicialmente el cliente OAuth administrado por Google, que admite usuarios internos de la organización. Para permitir cuentas externas como `@gmail.com`, configura una vez un cliente OAuth personalizado desde Cloud Console: **Cloud Run → ardiga-review → Security → IAP → Edit policy → Configure in IAP → Configure consent screen**, selecciona audiencia **External**, crea el cliente OAuth con **Auto generate credentials** y guarda. La política IAP sigue limitando el acceso a las cuentas expresamente autorizadas. Mantén el servicio privado mientras completas esta configuración.
4. El bootstrap usa los secretos `neo4j_uri`, `neo4j_username` y `neo4j_password`. Si alguno no existe, el script solicita su valor; los valores no se imprimen ni se guardan en el repositorio. Para rotar credenciales, agregue una nueva versión a los tres secretos afectados y vuelva a desplegar los servicios y el Job.
5. Configure Aura para aceptar la conexión saliente del servicio en la nube según la modalidad de red disponible en la cuenta. Mantenga la conexión cifrada `neo4j+s://`.

La instancia Aura es una dependencia externa a Google Cloud. La cuenta de servicio de ejecución debe tener acceso de lectura a las tres referencias de Secret Manager. El ID de usuario no se debe sustituir por el nombre de la instancia: se toma de las credenciales de la base.

## Ciclo de ingesta

1. Subir un PDF nuevo únicamente a `gs://<bucket>/incoming/ICID/`. Los sidecars YAML históricos no son entrada canónica y no se suben.
2. Eventarc llama a `POST /events/storage` en `ardiga-dispatcher`; el despachador solo acepta bucket configurado, prefijo `incoming/ICID/` y extensión `.pdf`. También transmite la generación del objeto para que una sobreescritura concurrente no cambie qué PDF procesa ese evento.
3. El despachador ejecuta el Job con `GCS_OBJECT`. El Job verifica alcance, descarga temporalmente el PDF, calcula SHA-256, y omite versiones ya publicadas o pendientes de revisión.
4. Docling extrae OCR/layout/tablas en CPU. Los modelos de Docling se descargan durante la construcción de la imagen con `docling-tools models download` y se conservan en `DOCLING_ARTIFACTS_PATH`; el Job no depende de descargar pesos de Hugging Face al arrancar. El control de calidad clasifica anomalías; solo esas tablas se envían como imagen y contexto a Gemini. Se conservan salida Docling, resultado visual y referencias espaciales.
5. El manifiesto valida contra `schemas/manifest.schema.json`. PDF, extracción, recortes, manifiesto y validación se guardan bajo `staging/<sha256>/`. El original se copia también a `archive/<sha256>/source.pdf`.
6. La ejecución queda como `REVIEW_REQUIRED` en Neo4j. Abre la URL de `ardiga-review` con una cuenta autorizada por IAP. La bandeja muestra los seis documentos ICID pendientes; el detalle muestra metadatos, afirmaciones, celdas, citas, páginas, coordenadas, contexto textual y motivos. No entrega PDF, imágenes de páginas ni URI de Storage al navegador.
7. Corrige únicamente valores ya existentes de metadatos, afirmaciones o celdas. Las citas y demás evidencia son de solo lectura. Guarda cambios con una nota opcional; cada versión conserva generación de Storage, revisor IAP, fecha y valores anteriores/nuevos. La API rechaza rutas a evidencia/estructura y conflictos de guardado concurrente.
8. Tras guardar, pulsa **Aprobar y publicar** y agrega una nota. El servidor verifica la identidad IAP, generación actual, contrato del manifiesto y respaldo de campos críticos antes de publicar. Si no puede verificarse una corrección, permanece en `REVIEW_REQUIRED`. El caso `ICID_2023-70.pdf` debe mostrar la discrepancia `02/2012`; no se publicará como `70/2023` a menos que la cita original respalde ese valor.

9. La publicación guarda el manifiesto revisado bajo `approved/<sha256>/`, preserva el manifiesto original, borradores y evidencia en `archive/<sha256>/`, y carga el grafo de forma idempotente. El estado pasa a `PUBLISHED` tras el commit.

## API de consultas

`POST /ask` en `ardiga-api` recibe `{"query":"pregunta libre en español","top_k":8}` y devuelve `answer` y `citations[]`. Acepta fecha explícita ISO y número de resolución como filtros opcionales. La búsqueda usa vectores y full-text en bloques y filas, con expansión de afirmaciones/cursos vinculados a evidencia; el texto de consulta nunca se transforma en Cypher. Si la evidencia falta, responde que no hay soporte suficiente.

El endpoint `GET /health` es para disponibilidad. Los endpoints de evento, consulta y aprobación permanecen privados por IAM; no habilitar invocación anónima.

## Backfill de embeddings

Después de aprobar los documentos, ejecutar el mismo Job con `JOB_MODE=embeddings` para rellenar vectores faltantes de bloques y filas. Ejemplo:

```powershell
gcloud run jobs execute ardiga-icid-ingest --region us-central1 --update-env-vars JOB_MODE=embeddings --wait
```

El índice Neo4j espera 768 dimensiones, igual que `text-multilingual-embedding-002`. Si se cambia el modelo o la dimensionalidad, actualizar el índice y volver a calcular todos los vectores de esa colección.

## Verificación operacional

- Confirmar seis ejecuciones en Cloud Run Jobs y seis registros en `REVIEW_REQUIRED` antes de aprobar.
- Confirmar que los seis PDFs están bajo `incoming/ICID/` y que cada documento tiene manifiesto y artefactos de validación en `staging/<sha256>/`.
- Reejecutar un PDF publicado: el estado SHA debe producir `SKIPPED_PUBLISHED` y no aumentar el grafo.
- Verificar que artefactos y PDF están bajo los prefijos esperados y que no hay acceso público al bucket.
- Verificar acceso IAP con una cuenta permitida y denegación con una no autorizada.
- Corregir, recargar y comprobar persistencia; probar conflicto por generación desactualizada y que evidencia/estructura no se pueda editar.
- Aprobar un documento con respaldo y comprobar `PUBLISHED`, `HAS_VERSION`, bloques y tabla/celdas con página/bbox.
- Ejecutar backfill, consultar el estado de índices en Neo4j y probar `/ask` con número de decreto, fecha y pregunta general.
- Revisar Cloud Logging para errores por etapa; fallos dejan el estado `FAILED`, no `PUBLISHED`.

## Refuerzo de tablas y reproceso de pendientes

El ETL `1.3.3` agrega salida estructurada para Gemini Vision, reintento ante JSON inválido y reparación conservadora de JSON, rutas de encabezados agrupados y un Job dedicado de reproceso que solo genera candidatos. Puede volver a procesar las tablas anómalas usando los recortes de `staging/<sha256>/`, sin repetir Docling/OCR. Los resultados reparados por JSON o VLM permanecen sujetos a revisión humana. El reproceso no modifica `IngestionRecord`, no cambia `REVIEW_REQUIRED` y no publica en Neo4j. Cada ejecución queda en `staging/<sha256>/runs/<etl_version>/<run_id>/` con `run.json`, manifiesto, extracción, validación, texto completo y resultados por tabla.

Antes de desplegar o reprocesar, respaldar el estado pendiente. El script copia el prefijo completo de `staging/<sha256>/` —incluyendo borradores y checkpoints— y el PDF fuente archivado a una ruta única:

Para la primera aplicación de este refuerzo se verificó el respaldo `pre-refuerzo-20261129-v2`. No usar `pre-refuerzo-20261129`: ese intento inicial quedó incompleto y está marcado como tal en el bucket.

```powershell
.\cloud\backup-review-state.ps1 -ProjectId tfm-ardiga-2026 -BackupId pre-refuerzo-20261129-v2
```

Actualizar la imagen solo después de que exista el índice de respaldo. Para cambios solo del ETL, este script crea una imagen versionada y actualiza los Jobs de ingesta/reproceso; conserva las revisiones y la configuración IAP de los Services:

```powershell
.\cloud\update-table-reconstruction.ps1 -ProjectId tfm-ardiga-2026 -BackupId pre-refuerzo-20261129-v2
```

Reprocesar los seis documentos después del despliegue:

```powershell
.\cloud\reprocess-icid.ps1 -ProjectId tfm-ardiga-2026 -BackupId pre-refuerzo-20261129-v2
```

Para repetir únicamente las tablas anómalas desde la extracción/crops ya existentes, pasar `-TablesOnly`; esto evita ejecutar nuevamente OCR/layout del documento:

```powershell
.\cloud\reprocess-icid.ps1 -ProjectId tfm-ardiga-2026 -BackupId pre-refuerzo-20261129-v2 -TablesOnly
```

Se puede pasar `-Sha256 <hash>` para procesar primero un solo documento. El script exige que exista el índice del respaldo, guarda cada ejecución con un identificador nuevo y limpia sus parámetros al terminar. Usa un Job separado para que Eventarc nunca pueda invocar accidentalmente el modo de reproceso. Las consultas autenticadas de revisión listan los candidatos; **Ver comparación** muestra sus tablas y métricas frente a la extracción vigente. **Usar este candidato en el borrador** conserva el borrador anterior en `staging/<sha256>/review/history/`, registra la identidad IAP y deja la ejecución seleccionada como base de revisión.

La aprobación sigue siendo manual. Las celdas de tablas editadas se aceptan como correcciones del revisor autenticado aunque su valor no aparezca en el texto OCR; el borrador conserva identidad, fecha, nota y valores anteriores/nuevos. `metadata.applies_to_cohorts` admite agregar o quitar elementos solo como lista JSON de cohortes `YYYYMM` o rangos `YYYYMM-YYYYMM` (máximo 100), y sus cambios también quedan auditados. La interfaz no muestra el PDF, por lo que el revisor debe contrastar encabezados, filas, valores, coordenadas, cohortes y celdas vacías con la fuente fuera de la interfaz. Resolución y afirmaciones se validan contra citas originales; si la resolución fue extraída erróneamente, se permite una excepción humana solo cuando el valor normalizado se corrigió explícitamente en el borrador y la aprobación incluye una nota. La excepción se registra en `review.human_review.manual_overrides` con valores anterior/nuevo, revisor y motivo. Si la estructura de filas/columnas es incorrecta, la interfaz actual no permite reconstruirla manualmente; el documento debe permanecer pendiente hasta resolver esa limitación o corregir el extractor.

El Job de reproceso utiliza el rol personalizado `ardigaGcsRunArtifacts` para reemplazar marcadores y checkpoints al reintentar. Su enlace IAM incluye la condición `resource.name` bajo `staging/*/runs/*`; no concede borrado de PDFs, borradores ni manifiestos originales. `cloud/update-reinforcement.ps1` crea o actualiza ese rol y su enlace condicionado antes de desplegar.

## Alcance y limitaciones del piloto

- Los documentos iniciales deben pasar revisión humana; el plan de aprobación automática no está habilitado.
- La revisión expone elementos y evidencia textual, pero no el PDF ni imágenes de página. Las correcciones de celdas quedan bajo responsabilidad del revisor autenticado y se auditan; resolución y afirmaciones críticas siguen requiriendo respaldo textual verificable.
- La respuesta temporal filtra por las fechas de vigencia del documento. La aplicabilidad jurídica granular a una regla/artículo sigue dependiendo de afirmaciones con vigencia verificable; no se debe interpretar ausencia de fecha como confirmación de vigencia.
- El repositorio no despliega automáticamente recursos cloud desde CI/CD; `cloud/deploy.ps1` hace el bootstrap repetible desde un equipo con gcloud autenticado.
- La imagen se construye usando `cloud/cloudbuild.yaml`, que carga la imagen existente como caché para evitar volver a descargar dependencias y modelos en cada despliegue.
