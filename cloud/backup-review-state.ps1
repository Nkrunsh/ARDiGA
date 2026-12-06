param(
    [string]$ProjectId = 'tfm-ardiga-2026',
    [string]$BucketName = "ardiga-icid-$ProjectId",
    [string]$BackupId = ''
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Gcloud = (Get-Command gcloud -ErrorAction Stop).Source
$Sha256s = @(
    'c01203608ba24109852d7e50fef6d95f11ccea8dcc4438b6c2a3bfa03d57ea66',
    '23d065b97b6b16f51073a58f4c6580331695facc9b980e3c90e934b843974170',
    'bea3e17544e7180c42d77f3fd1b9df315b2f00b77e0947e5543906ded97ec915',
    'f80d7bda1db9f9fe2c98e663db1b1699df2c414aecc6c11c34716cc366221d49',
    '77492a6a0c53e59529a7dc6f5450815c72681d3247f128fe7a464b0c7d697ade',
    '86fd4e79a757314352f15daf3e82d09be843730560552b7cf3e3110ecc20417e'
)

if (-not $BackupId) { $BackupId = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmssZ') }
if ($BackupId -notmatch '^[A-Za-z0-9._-]{1,80}$') { throw 'BackupId solo admite letras, números, punto, guion y guion bajo.' }
Remove-Item Env:SSLKEYLOGFILE -ErrorAction SilentlyContinue

function Invoke-Gcloud([string[]]$Arguments) {
    & $Gcloud @Arguments
    if ($LASTEXITCODE -ne 0) { throw "gcloud falló ($LASTEXITCODE): gcloud $($Arguments -join ' ')" }
}

Invoke-Gcloud @('config','set','project',$ProjectId)
Invoke-Gcloud @('storage','buckets','describe',"gs://$BucketName")
$backupRoot = "gs://$BucketName/archive/reprocessing-backups/$BackupId"
$entries = @()
foreach ($sha in $Sha256s) {
    Invoke-Gcloud @('storage','ls',"gs://$BucketName/staging/$sha/manifest.yaml")
    $sourceTree = "gs://$BucketName/staging/$sha"
    $targetTree = "$backupRoot/staging/$sha"
    Invoke-Gcloud @('storage','rsync','--recursive',$sourceTree,$targetTree)
    foreach ($relative in @('manifest.yaml','extraction.json','validation.json','full_text.md','checkpoints/1.2.0/extraction.json','checkpoints/1.2.0/metadata_candidate.json')) {
        Invoke-Gcloud @('storage','ls',"$backupRoot/staging/$sha/$relative")
    }
    $sourcePdf = "gs://$BucketName/archive/$sha/source.pdf"
    Invoke-Gcloud @('storage','ls',$sourcePdf)
    Invoke-Gcloud @('storage','cp',$sourcePdf,"$backupRoot/archive/$sha/source.pdf")
    $entries += [ordered]@{ sha256 = $sha; staged_prefix = "$backupRoot/staging/$sha/"; source_pdf = "$backupRoot/archive/$sha/source.pdf" }
}

$index = [ordered]@{
    created_at = [DateTime]::UtcNow.ToString('o')
    project_id = $ProjectId
    bucket = $BucketName
    backup_id = $BackupId
    purpose = 'Pre-refuerzo: estado ICID pendiente y artefactos previos al reproceso.'
    documents = $entries
}
$tempIndex = Join-Path ([System.IO.Path]::GetTempPath()) ("ardiga-backup-{0}.json" -f [guid]::NewGuid().ToString('N'))
try {
    $index | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $tempIndex -Encoding utf8
    Invoke-Gcloud @('storage','cp',$tempIndex,"$backupRoot/backup-index.json")
} finally {
    Remove-Item -LiteralPath $tempIndex -Force -ErrorAction SilentlyContinue
}
Write-Output "Respaldo completo: $backupRoot/backup-index.json"
