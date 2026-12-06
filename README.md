# ARDiGA PoC — código de despliegue

Paquete del prototipo serverless ARDiGA para el piloto ICID. Conserva el código de runtime, los scripts de despliegue, los contratos de datos y la documentación técnica necesaria para revisar y reconstruir el entorno.

## Contenido

- `src/`: API de consulta, dispatcher, ETL, publicación, revisión HITL y aplicaciones web.
- `cloud/`: despliegue, Cloud Build, ejecución local, respaldo y actualización de servicios.
- `schemas/` y `neo4j/`: contrato del manifiesto y esquema de nodos/índices.
- `docs/`: guía de Google Cloud y arquitectura.
- `tests/`: pruebas del código del paquete.
- `Dockerfile`, `requirements.txt`, `.dockerignore` y `.gcloudignore`.

## Datos excluidos

No se incluyen PDFs, manifiestos YAML de documentos, credenciales, secretos, archivos locales de métricas ni cachés de Python. Los seis PDFs ICID deben copiarse manualmente a `Carreras Decretos/ICID/` antes de ejecutar `cloud/deploy.ps1`. Los nombres esperados son `ICID_2012-2.pdf`, `ICID_2016-119.pdf`, `ICID_2016-128.pdf`, `ICID_2019-69.pdf`, `ICID_2019-106.pdf` e `ICID_2023-70.pdf`.

## Despliegue

Requisitos: Google Cloud CLI autenticado, PowerShell, facturación y permisos para aprovisionar servicios, Cloud Run, Storage, Eventarc, Secret Manager, Vertex AI, Cloud Build y Artifact Registry. Neo4j Aura se configura mediante secretos; no se guardan credenciales en este paquete.

Desde esta carpeta, después de agregar los PDFs requeridos:

```powershell
.\cloud\deploy.ps1 -ProjectId <ID_PROYECTO_GCP>
```

El script despliega recursos en el proyecto indicado, configura permisos y servicios, solicita los secretos que falten y carga los seis PDFs. La creación o actualización de recursos puede generar cargos en Google Cloud. Revisa primero `docs/deployment/google-cloud.md` y valida que el proyecto, la región y los recursos existentes sean los correctos.

Para ejecutar solo el proxy/interfaz de consulta local, consulta `cloud/run-local-query.ps1` y la guía de despliegue.

## Nota de versión

Este paquete reproduce el código fuente disponible al 5 de diciembre de 2026. No incluye un volcado del grafo ni corrige los problemas de identidad, temporalidad o clasificación de tablas detectados en la auditoría; consulta los informes y el estado de Neo4j antes de una nueva publicación.
