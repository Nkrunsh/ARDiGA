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
Invoke-Gcloud @('storage','ls',"gs://$BucketName/archive/reprocessing-backups/$BackupId/backup-index.json")

$buildId = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ')
$image = "$Region-docker.pkg.dev/$ProjectId/ardiga/ardiga:table-reconstruction-1-3-3-$buildId"
$buildBucket = "ardiga-build-$ProjectId"
$cacheImage = (& $Gcloud run jobs describe ardiga-icid-reprocess --project $ProjectId --region $Region --format='value(spec.template.spec.template.spec.containers[0].image)')
if ($LASTEXITCODE -ne 0 -or -not $cacheImage) { throw 'No se pudo obtener la imagen actual del Job como caché de construcción.' }
Invoke-Gcloud @('builds','submit','--project',$ProjectId,
    '--service-account',"projects/$ProjectId/serviceAccounts/ardiga-builder@$ProjectId.iam.gserviceaccount.com",
    '--gcs-source-staging-dir',"gs://$buildBucket/source",
    '--config','cloud/cloudbuild.yaml',
    '--substitutions',"_IMAGE=$image,_CACHE_IMAGE=$cacheImage,_LOGS_BUCKET=gs://$buildBucket",'.')

# Only the ETL Jobs need the table-reconstruction code. Review/API services keep
# their current revisions and IAP configuration.
Invoke-Gcloud @('run','jobs','update','ardiga-icid-ingest','--project',$ProjectId,'--region',$Region,'--image',$image,'--update-env-vars','VERTEX_LOCATION=global')
Invoke-Gcloud @('run','jobs','update','ardiga-icid-reprocess','--project',$ProjectId,'--region',$Region,'--image',$image,'--update-env-vars','VERTEX_LOCATION=global')
Write-Output "ETL Jobs actualizados con $image"
