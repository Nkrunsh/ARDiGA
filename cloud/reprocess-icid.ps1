param(
    [Parameter(Mandatory = $true)][string]$BackupId,
    [string]$ProjectId = 'tfm-ardiga-2026',
    [string]$BucketName = "ardiga-icid-$ProjectId",
    [string]$Region = 'us-central1',
    [string[]]$Sha256 = @(),
    [switch]$TablesOnly
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$Gcloud = (Get-Command gcloud -ErrorAction Stop).Source
Remove-Item Env:SSLKEYLOGFILE -ErrorAction SilentlyContinue
if ($BackupId -notmatch '^[A-Za-z0-9._-]{1,80}$') { throw 'BackupId solo admite letras, números, punto, guion y guion bajo.' }

function Invoke-Gcloud([string[]]$Arguments) {
    & $Gcloud @Arguments
    if ($LASTEXITCODE -ne 0) { throw "gcloud falló ($LASTEXITCODE): gcloud $($Arguments -join ' ')" }
}

Invoke-Gcloud @('config','set','project',$ProjectId)
$backupIndex = "gs://$BucketName/archive/reprocessing-backups/$BackupId/backup-index.json"
Invoke-Gcloud @('storage','ls',$backupIndex)
if (-not $Sha256.Count) {
    $Sha256 = @(
        'c01203608ba24109852d7e50fef6d95f11ccea8dcc4438b6c2a3bfa03d57ea66',
        '23d065b97b6b16f51073a58f4c6580331695facc9b980e3c90e934b843974170',
        'bea3e17544e7180c42d77f3fd1b9df315b2f00b77e0947e5543906ded97ec915',
        'f80d7bda1db9f9fe2c98e663db1b1699df2c414aecc6c11c34716cc366221d49',
        '77492a6a0c53e59529a7dc6f5450815c72681d3247f128fe7a464b0c7d697ade',
        '86fd4e79a757314352f15daf3e82d09be843730560552b7cf3e3110ecc20417e'
    )
}

try {
    foreach ($sha in $Sha256) {
        if ($sha -notmatch '^[a-f0-9]{64}$') { throw "SHA-256 no válido: $sha" }
        $runId = "table-repair-1-3-3-$(Get-Date -Format 'yyyyMMddTHHmmss')-$([guid]::NewGuid().ToString('N').Substring(0,8))-$($sha.Substring(0,8))"
        Write-Output "Reprocesando $sha como $runId"
        $overrides = "REPROCESS_SHA=$sha,REPROCESS_RUN_ID=$runId"
        if ($TablesOnly) { $overrides += ",REPROCESS_BASE_PREFIX=staging/$sha" }
        Invoke-Gcloud @('run','jobs','execute','ardiga-icid-reprocess','--project',$ProjectId,'--region',$Region,
            '--update-env-vars',$overrides,'--wait')
    }
} finally {
    & $Gcloud run jobs update ardiga-icid-reprocess --project $ProjectId --region $Region --remove-env-vars REPROCESS_SHA,REPROCESS_RUN_ID,REPROCESS_BASE_PREFIX
    if ($LASTEXITCODE -ne 0) { Write-Warning 'No se pudieron limpiar los parámetros del Job de reproceso; el Job de ingesta normal no fue modificado.' }
}
