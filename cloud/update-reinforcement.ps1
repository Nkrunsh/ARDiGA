param(
    [Parameter(Mandatory = $true)][string]$BackupId,
    [string]$ProjectId = 'tfm-ardiga-2026',
    [string]$BucketName = "ardiga-icid-$ProjectId",
    [string]$Region = 'us-central1'
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Gcloud = (Get-Command gcloud -ErrorAction Stop).Source
Remove-Item Env:SSLKEYLOGFILE -ErrorAction SilentlyContinue

function Invoke-Gcloud([string[]]$Arguments) {
    & $Gcloud @Arguments
    if ($LASTEXITCODE -ne 0) { throw "gcloud falló ($LASTEXITCODE): gcloud $($Arguments -join ' ')" }
}

Invoke-Gcloud @('config','set','project',$ProjectId)
$backupIndex = "gs://$BucketName/archive/reprocessing-backups/$BackupId/backup-index.json"
Invoke-Gcloud @('storage','ls',$backupIndex)
$jobServiceAccount = "ardiga-ingest@$ProjectId.iam.gserviceaccount.com"

# The reprocessing Job retries by updating run.json/checkpoints. Keep object
# deletion disabled for PDFs, original manifests and review drafts; permit it
# only under staging/*/runs/* for retry-safe candidate artifacts.
$runArtifactRole = 'ardigaGcsRunArtifacts'
$runArtifactPermissions = 'storage.objects.create,storage.objects.get,storage.objects.list,storage.objects.update,storage.objects.delete'
& $Gcloud iam roles describe $runArtifactRole --project $ProjectId --format='value(name)' *> $null
if ($LASTEXITCODE -eq 0) {
    Invoke-Gcloud @('iam','roles','update',$runArtifactRole,'--project',$ProjectId,
        '--title','ARDiGA GCS run artifacts',
        '--description','Read, create, update, and retry staged reprocessing run artifacts',
        '--permissions',$runArtifactPermissions,'--stage','GA')
} else {
    Invoke-Gcloud @('iam','roles','create',$runArtifactRole,'--project',$ProjectId,
        '--title','ARDiGA GCS run artifacts',
        '--description','Read, create, update, and retry staged reprocessing run artifacts',
        '--permissions',$runArtifactPermissions,'--stage','GA')
}
Invoke-Gcloud @('storage','buckets','add-iam-policy-binding',"gs://$BucketName",
    '--member',"serviceAccount:$jobServiceAccount",
    '--role',"projects/$ProjectId/roles/$runArtifactRole",
    "--condition=title=staged-run-artifacts,description=Permit replacing retryable run artifacts only under staging runs prefixes,expression=resource.type == 'storage.googleapis.com/Object' && resource.name.extract('projects/_/buckets/$BucketName/objects/staging/{document}/runs/') != ''")

$buildId = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$image = "$Region-docker.pkg.dev/$ProjectId/ardiga/ardiga:reinforcement-1-3-2-$buildId"
$buildBucket = "ardiga-build-$ProjectId"
Invoke-Gcloud @('builds','submit','--project',$ProjectId,
    '--service-account',"projects/$ProjectId/serviceAccounts/ardiga-builder@$ProjectId.iam.gserviceaccount.com",
    '--gcs-source-staging-dir',"gs://$buildBucket/source",
    '--config','cloud/cloudbuild.yaml',
    '--substitutions',"_IMAGE=$image,_CACHE_IMAGE=$Region-docker.pkg.dev/$ProjectId/ardiga/ardiga:latest,_LOGS_BUCKET=gs://$buildBucket",'.')

# Update the existing resources in place; their service accounts, IAP, secrets,
# ingress and IAM policies stay attached to the current resource configuration.
Invoke-Gcloud @('run','jobs','update','ardiga-icid-ingest','--project',$ProjectId,'--region',$Region,'--image',$image)
Invoke-Gcloud @('run','jobs','deploy','ardiga-icid-reprocess','--project',$ProjectId,'--region',$Region,
    '--image',$image,'--command','python','--args=-m,src.job','--service-account',$jobServiceAccount,
    '--cpu','4','--memory','16Gi','--task-timeout','3600','--max-retries','2','--tasks','1',
    '--set-env-vars',"JOB_MODE=reprocess,GOOGLE_CLOUD_PROJECT=$ProjectId,GOOGLE_CLOUD_LOCATION=$Region,ARDIGA_BUCKET=$BucketName,VERTEX_LOCATION=global,EMBEDDING_LOCATION=$Region,GEMINI_MODEL=gemini-3.5-flash,EMBEDDING_MODEL=text-multilingual-embedding-002",
    '--set-secrets=NEO4J_URI=neo4j_uri:latest,NEO4J_PASSWORD=neo4j_password:latest,NEO4J_USERNAME=neo4j_username:latest')
foreach ($service in @('ardiga-review','ardiga-dispatcher','ardiga-api')) {
    $arguments = @('run','deploy',$service,'--project',$ProjectId,'--region',$Region,'--image',$image,'--no-allow-unauthenticated')
    if ($service -eq 'ardiga-review') { $arguments += '--iap' }
    Invoke-Gcloud $arguments
}
Write-Output "Refuerzo desplegado con imagen $image"
