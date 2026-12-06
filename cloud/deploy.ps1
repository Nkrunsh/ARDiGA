param(
    [Parameter(Mandatory = $true)][string]$ProjectId,
    [string]$BucketName = "ardiga-icid-$ProjectId",
    [string[]]$ReviewerEmails = @()
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Region = 'us-central1'
$Image = "$Region-docker.pkg.dev/$ProjectId/ardiga/ardiga:latest"
$ApiService = 'ardiga-api'
$DispatcherService = 'ardiga-dispatcher'
$ReviewService = 'ardiga-review'
$IngestJob = 'ardiga-icid-ingest'
$BuildBucketName = "ardiga-build-$ProjectId"
$QueryServiceAccount = "ardiga-query@$ProjectId.iam.gserviceaccount.com"
$PilotSourceFiles = 'ICID_2012-2.pdf;ICID_2016-119.pdf;ICID_2016-128.pdf;ICID_2019-69.pdf;ICID_2019-106.pdf;ICID_2023-70.pdf'
$DispatcherServiceAccount = "ardiga-dispatch@$ProjectId.iam.gserviceaccount.com"
$PublisherServiceAccount = "ardiga-publisher@$ProjectId.iam.gserviceaccount.com"
$JobServiceAccount = "ardiga-ingest@$ProjectId.iam.gserviceaccount.com"
$BuildServiceAccount = "ardiga-builder@$ProjectId.iam.gserviceaccount.com"
$EventarcServiceAccount = "ardiga-eventarc@$ProjectId.iam.gserviceaccount.com"

function Invoke-Gcloud([string[]]$Arguments) {
    & gcloud @Arguments
    if ($LASTEXITCODE -ne 0) { throw "gcloud falló ($LASTEXITCODE): gcloud $($Arguments -join ' ')" }
}

function Ensure-ServiceAccount([string]$Name, [string]$DisplayName) {
    & gcloud iam service-accounts describe $Name --project $ProjectId *> $null
    if ($LASTEXITCODE -ne 0) {
        Invoke-Gcloud @('iam','service-accounts','create',($Name.Split('@')[0]),'--project',$ProjectId,'--display-name',$DisplayName)
    }
}

function Ensure-Secret([string]$Name, [string]$Prompt, [bool]$Sensitive) {
    & gcloud secrets describe $Name --project $ProjectId *> $null
    if ($LASTEXITCODE -ne 0) {
        Invoke-Gcloud @('secrets','create',$Name,'--project',$ProjectId,'--replication-policy','user-managed','--locations',$Region)
        $value = if ($Sensitive) { Read-Host $Prompt -AsSecureString } else { Read-Host $Prompt }
        if ($Sensitive) {
            $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($value)
            try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
            finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
        } else { $plain = [string]$value }
        $tempSecret = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
        try {
            [System.IO.File]::WriteAllText($tempSecret, $plain, [System.Text.UTF8Encoding]::new($false))
            Invoke-Gcloud @('secrets','versions','add',$Name,'--project',$ProjectId,"--data-file=$tempSecret")
        } finally {
            if (Test-Path -LiteralPath $tempSecret) { Remove-Item -LiteralPath $tempSecret -Force }
            $plain = $null
            $value = $null
        }
    }
}

if (-not (Get-Command gcloud -ErrorAction SilentlyContinue)) { throw 'No se encontró gcloud CLI. Instale Google Cloud CLI y vuelva a ejecutar.' }
Invoke-Gcloud @('config','set','project',$ProjectId)
Invoke-Gcloud @('services','enable','run.googleapis.com','cloudbuild.googleapis.com','artifactregistry.googleapis.com','storage.googleapis.com','eventarc.googleapis.com','secretmanager.googleapis.com','aiplatform.googleapis.com','logging.googleapis.com','monitoring.googleapis.com','iam.googleapis.com','serviceusage.googleapis.com','cloudresourcemanager.googleapis.com','pubsub.googleapis.com','iap.googleapis.com','--project',$ProjectId)
$ProjectNumber = (& gcloud projects describe $ProjectId --format='value(projectNumber)' | Out-String).Trim()
if (-not $ProjectNumber) { throw "No se pudo resolver el número del proyecto $ProjectId" }

# Direct Cloud Storage Eventarc events publish through Pub/Sub transport.
$StorageServiceAgent = [string](& gcloud storage service-agent --project $ProjectId 2>$null | Out-String).Trim()
if ($LASTEXITCODE -ne 0 -or -not $StorageServiceAgent) { throw "No se pudo obtener el agente de servicio de Cloud Storage para $ProjectId" }
Invoke-Gcloud @('projects','add-iam-policy-binding',$ProjectId,'--member',"serviceAccount:$StorageServiceAgent",'--role','roles/pubsub.publisher')

& gcloud storage buckets describe "gs://$BucketName" *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('storage','buckets','create',"gs://$BucketName",'--project',$ProjectId,'--location',$Region,'--uniform-bucket-level-access','--public-access-prevention')
}
Invoke-Gcloud @('storage','buckets','update',"gs://$BucketName",'--versioning')

& gcloud artifacts repositories describe ardiga --project $ProjectId --location $Region *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('artifacts','repositories','create','ardiga','--project',$ProjectId,'--repository-format','docker','--location',$Region,'--description','ARDiGA Cloud Run images')
}

& gcloud storage buckets describe "gs://$BuildBucketName" *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('storage','buckets','create',"gs://$BuildBucketName",'--project',$ProjectId,'--location',$Region,'--uniform-bucket-level-access','--public-access-prevention')
}

Ensure-ServiceAccount $QueryServiceAccount 'ARDiGA query API'
Ensure-ServiceAccount $DispatcherServiceAccount 'ARDiGA Eventarc dispatcher'
Ensure-ServiceAccount $PublisherServiceAccount 'ARDiGA review and graph publisher'
Ensure-ServiceAccount $JobServiceAccount 'ARDiGA ICID ingestion job'
Ensure-ServiceAccount $BuildServiceAccount 'ARDiGA Cloud Build image builder'
Ensure-ServiceAccount $EventarcServiceAccount 'ARDiGA Cloud Storage Eventarc trigger'
Ensure-Secret 'neo4j_uri' 'URI neo4j+s de Neo4j Aura' $false
Ensure-Secret 'neo4j_password' 'Contraseña de Neo4j Aura' $true
Ensure-Secret 'neo4j_username' 'Usuario de Neo4j Aura' $false
& gcloud iam roles describe ardigaGcsObjectAccess --project $ProjectId *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('iam','roles','create','ardigaGcsObjectAccess','--project',$ProjectId,'--title','ARDiGA GCS object access','--description','Read and write ARDiGA artifacts without deleting source objects','--permissions','storage.objects.get,storage.objects.create,storage.objects.update,storage.objects.list','--stage','GA')
}

foreach ($ServiceAccount in @($QueryServiceAccount, $JobServiceAccount, $PublisherServiceAccount)) {
    Invoke-Gcloud @('secrets','add-iam-policy-binding','neo4j_uri','--project',$ProjectId,'--member',"serviceAccount:$ServiceAccount",'--role','roles/secretmanager.secretAccessor')
    Invoke-Gcloud @('secrets','add-iam-policy-binding','neo4j_password','--project',$ProjectId,'--member',"serviceAccount:$ServiceAccount",'--role','roles/secretmanager.secretAccessor')
    Invoke-Gcloud @('secrets','add-iam-policy-binding','neo4j_username','--project',$ProjectId,'--member',"serviceAccount:$ServiceAccount",'--role','roles/secretmanager.secretAccessor')
}
foreach ($ServiceAccount in @($QueryServiceAccount, $JobServiceAccount)) {
    Invoke-Gcloud @('projects','add-iam-policy-binding',$ProjectId,'--member',"serviceAccount:$ServiceAccount",'--role','roles/aiplatform.user')
}
foreach ($ServiceAccount in @($JobServiceAccount, $PublisherServiceAccount)) {
    Invoke-Gcloud @('storage','buckets','add-iam-policy-binding',"gs://$BucketName",'--member',"serviceAccount:$ServiceAccount",'--role',"projects/$ProjectId/roles/ardigaGcsObjectAccess")
}
& gcloud iam roles describe ardigaReviewDraftReplace --project $ProjectId *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('iam','roles','create','ardigaReviewDraftReplace','--project',$ProjectId,'--title','ARDiGA review draft replacement','--description','Allow replacing only staged review draft objects','--permissions','storage.objects.delete','--stage','GA')
}
$DraftDeleteCondition = "--condition=title=ardiga-review-draft-only,description=Allow replacing staging review draft objects only,expression=resource.type == 'storage.googleapis.com/Object' && resource.name.startsWith('projects/_/buckets/$BucketName/objects/staging/') && resource.name.endsWith('/review/draft.json')"
Invoke-Gcloud @('projects','add-iam-policy-binding',$ProjectId,'--member',"serviceAccount:$PublisherServiceAccount",'--role',"projects/$ProjectId/roles/ardigaReviewDraftReplace",$DraftDeleteCondition)
Invoke-Gcloud @('projects','add-iam-policy-binding',$ProjectId,'--member',"serviceAccount:$BuildServiceAccount",'--role','roles/logging.logWriter')
Invoke-Gcloud @('storage','buckets','add-iam-policy-binding',"gs://$BuildBucketName",'--member',"serviceAccount:$BuildServiceAccount",'--role','roles/storage.admin')
Invoke-Gcloud @('artifacts','repositories','add-iam-policy-binding','ardiga','--project',$ProjectId,'--location',$Region,'--member',"serviceAccount:$BuildServiceAccount",'--role','roles/artifactregistry.writer')
$DeployerAccount = (& gcloud auth list --filter=status:ACTIVE --format='value(account)' | Out-String).Trim()
if (-not $DeployerAccount) { throw 'No hay una cuenta gcloud activa para autorizar el servicio de compilación.' }
Invoke-Gcloud @('iam','service-accounts','add-iam-policy-binding',$BuildServiceAccount,'--project',$ProjectId,'--member',"user:$DeployerAccount",'--role','roles/iam.serviceAccountUser')
Invoke-Gcloud @('projects','add-iam-policy-binding',$ProjectId,'--member',"serviceAccount:$EventarcServiceAccount",'--role','roles/eventarc.eventReceiver')

Invoke-Gcloud @('builds','submit','--project',$ProjectId,'--service-account',"projects/$ProjectId/serviceAccounts/$BuildServiceAccount",'--gcs-source-staging-dir',"gs://$BuildBucketName/source",'--config','cloud/cloudbuild.yaml','--substitutions',"_IMAGE=$Image,_CACHE_IMAGE=$Image,_LOGS_BUCKET=gs://$BuildBucketName",'.')
Invoke-Gcloud @('run','jobs','deploy',$IngestJob,'--project',$ProjectId,'--region',$Region,'--image',$Image,'--command','python','--args=-m,src.job','--service-account',$JobServiceAccount,'--cpu','4','--memory','16Gi','--task-timeout','3600','--max-retries','2','--tasks','1','--set-env-vars',"JOB_MODE=ingest,GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=$Region,ARDIGA_BUCKET=$BucketName,VERTEX_LOCATION=global,EMBEDDING_LOCATION=$Region,GEMINI_MODEL=gemini-3.5-flash,EMBEDDING_MODEL=text-multilingual-embedding-002","--set-secrets=NEO4J_URI=neo4j_uri:latest,NEO4J_PASSWORD=neo4j_password:latest,NEO4J_USERNAME=neo4j_username:latest")
Invoke-Gcloud @('run','jobs','add-iam-policy-binding',$IngestJob,'--project',$ProjectId,'--region',$Region,'--member',"serviceAccount:$DispatcherServiceAccount",'--role','roles/run.jobsExecutorWithOverrides')

Invoke-Gcloud @('run','deploy',$ApiService,'--project',$ProjectId,'--region',$Region,'--image',$Image,'--service-account',$QueryServiceAccount,'--command','uvicorn','--args=src.api:app,--host,0.0.0.0,--port,8080','--cpu','2','--memory','2Gi','--timeout','900','--concurrency','20','--no-allow-unauthenticated','--set-env-vars',"GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=$Region,VERTEX_LOCATION=global,EMBEDDING_LOCATION=$Region,GEMINI_MODEL=gemini-3.5-flash,EMBEDDING_MODEL=text-multilingual-embedding-002,ARDIGA_PILOT_SOURCE_FILES=$PilotSourceFiles","--set-secrets=NEO4J_URI=neo4j_uri:latest,NEO4J_PASSWORD=neo4j_password:latest,NEO4J_USERNAME=neo4j_username:latest")
Invoke-Gcloud @('run','deploy',$DispatcherService,'--project',$ProjectId,'--region',$Region,'--image',$Image,'--service-account',$DispatcherServiceAccount,'--command','uvicorn','--args=src.dispatcher:app,--host,0.0.0.0,--port,8080','--cpu','1','--memory','512Mi','--timeout','60','--concurrency','20','--no-allow-unauthenticated','--set-env-vars',"GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=$Region,ARDIGA_BUCKET=$BucketName,INGEST_JOB_NAME=$IngestJob")
Invoke-Gcloud @('run','deploy',$ReviewService,'--project',$ProjectId,'--region',$Region,'--image',$Image,'--service-account',$PublisherServiceAccount,'--command','uvicorn','--args=src.review_api:app,--host,0.0.0.0,--port,8080','--cpu','1','--memory','1Gi','--timeout','900','--concurrency','10','--no-allow-unauthenticated','--iap','--set-env-vars',"GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=$Region,ARDIGA_BUCKET=$BucketName,IAP_AUDIENCE=/projects/$ProjectNumber/locations/$Region/services/$ReviewService","--set-secrets=NEO4J_URI=neo4j_uri:latest,NEO4J_PASSWORD=neo4j_password:latest,NEO4J_USERNAME=neo4j_username:latest")

# Direct Cloud Run IAP uses its service agent to invoke the private review service.
$IapServiceAgent = "service-$ProjectNumber@gcp-sa-iap.iam.gserviceaccount.com"
Invoke-Gcloud @('run','services','add-iam-policy-binding',$ReviewService,'--project',$ProjectId,'--region',$Region,'--member',"serviceAccount:$IapServiceAgent",'--role','roles/run.invoker')
$DeployerAccount = (& gcloud auth list --filter=status:ACTIVE --format='value(account)' | Out-String).Trim()
if (-not $ReviewerEmails -or $ReviewerEmails.Count -eq 0) { $ReviewerEmails = @($DeployerAccount) }
foreach ($ReviewerEmail in $ReviewerEmails) {
    if ($ReviewerEmail -notmatch '^[^@\s]+@[^@\s]+\.[^@\s]+$') { throw "Correo de revisor inválido: $ReviewerEmail" }
    Invoke-Gcloud @('iap','web','add-iam-policy-binding','--project',$ProjectId,'--resource-type','cloud-run','--service',$ReviewService,'--region',$Region,'--member',"user:$ReviewerEmail",'--role','roles/iap.httpsResourceAccessor')
}
Invoke-Gcloud @('run','services','add-iam-policy-binding',$DispatcherService,'--project',$ProjectId,'--region',$Region,'--member',"serviceAccount:$EventarcServiceAccount",'--role','roles/run.invoker')

$TriggerName = 'ardiga-icid-storage-finalized'
& gcloud eventarc triggers describe $TriggerName --project $ProjectId --location $Region *> $null
if ($LASTEXITCODE -ne 0) {
    Invoke-Gcloud @('eventarc','triggers','create',$TriggerName,'--project',$ProjectId,'--location',$Region,'--destination-run-service',$DispatcherService,'--destination-run-region',$Region,'--destination-run-path','/events/storage','--event-filters','type=google.cloud.storage.object.v1.finalized',"--event-filters=bucket=$BucketName",'--service-account',$EventarcServiceAccount)
}

$IcidDirectory = Join-Path (Split-Path $PSScriptRoot -Parent) 'Carreras Decretos\ICID'
$Pdfs = @(Get-ChildItem -LiteralPath $IcidDirectory -Filter '*.pdf' -File)
if ($Pdfs.Count -ne 6) { throw "Se esperaban exactamente seis PDFs ICID; se encontraron $($Pdfs.Count) en $IcidDirectory" }
foreach ($Pdf in $Pdfs) {
    Invoke-Gcloud @('storage','cp',$Pdf.FullName,"gs://$BucketName/incoming/ICID/$($Pdf.Name)")
}

Write-Host "Despliegue listo. Bucket: gs://$BucketName | Consulta: $(gcloud run services describe $ApiService --project $ProjectId --region $Region --format='value(status.url)') | Revisión: $(gcloud run services describe $ReviewService --project $ProjectId --region $Region --format='value(status.url)')"
Write-Host 'Los PDFs se procesarán de forma asíncrona; la API privada ardiga-review lista ingestas y registra aprobaciones.'
