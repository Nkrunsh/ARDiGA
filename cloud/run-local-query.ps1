param(
    [string]$ProjectId = 'tfm-ardiga-2026',
    [string]$Region = 'us-central1',
    [int]$ProxyPort = 8081,
    [int]$AppPort = 8080,
    [int]$DailyLimit = 20
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$Gcloud = Get-Command gcloud.cmd -ErrorAction SilentlyContinue
if (-not $Gcloud) {
    $KnownPath = 'C:\Users\to_th\AppData\Local\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd'
    if (Test-Path -LiteralPath $KnownPath) { $GcloudPath = $KnownPath }
    else { throw 'No se encontró gcloud.cmd. Instala Google Cloud CLI o agrégalo al PATH.' }
} else {
    $GcloudPath = $Gcloud.Source
}

$env:SSLKEYLOGFILE = $null
$CaBundle = Join-Path $env:TEMP 'ardiga-windows-roots.pem'
$Certificates = @(Get-ChildItem Cert:\LocalMachine\Root; Get-ChildItem Cert:\CurrentUser\Root)
$Pem = foreach ($Certificate in $Certificates) {
    '-----BEGIN CERTIFICATE-----'
    ([regex]::Matches([Convert]::ToBase64String($Certificate.RawData), '.{1,64}') | ForEach-Object Value)
    '-----END CERTIFICATE-----'
}
Set-Content -LiteralPath $CaBundle -Value $Pem -Encoding ascii
$env:CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE = $CaBundle
$ProxyCommand = "`"$GcloudPath`" run services proxy ardiga-api --project $ProjectId --region $Region --port $ProxyPort"
$ProxyArgs = "/d /c `"$ProxyCommand`""
$Proxy = Start-Process -FilePath 'cmd.exe' -ArgumentList $ProxyArgs -PassThru -WindowStyle Hidden

try {
    Start-Sleep -Seconds 3
    if ($Proxy.HasExited) { throw 'El proxy gcloud terminó. Verifica tu sesión y el rol roles/run.invoker sobre ardiga-api.' }
    $env:ARDIGA_QUERY_UPSTREAM = "http://127.0.0.1:$ProxyPort"
    $env:ARDIGA_DAILY_QUERY_LIMIT = [string]$DailyLimit
    $env:ARDIGA_LOCAL_PORT = [string]$AppPort
    Write-Host "ARDiGA local estará disponible en http://127.0.0.1:$AppPort"
    Write-Host 'No cierres esta ventana durante la evaluación.'
    $Python = 'C:\Users\to_th\AppData\Local\Python\bin\python.exe'
    if (-not (Test-Path -LiteralPath $Python)) { $Python = (Get-Command python -ErrorAction Stop).Source }
    & $Python -m src.local_query_app
    if ($LASTEXITCODE -ne 0) { throw "Uvicorn terminó con código $LASTEXITCODE" }
}
finally {
    if ($Proxy -and -not $Proxy.HasExited) {
        & taskkill.exe /PID $Proxy.Id /T /F *> $null
    }
    if (Test-Path -LiteralPath $CaBundle) { Remove-Item -LiteralPath $CaBundle -Force }
}
