param(
    [int]$Port = 5001,
    [string]$HostAddress = "0.0.0.0"
)

$Root = Split-Path $PSScriptRoot -Parent
Set-Location $Root
$Py = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "python"
}

$env:TMS_API_HOST = $HostAddress
$env:TMS_API_PORT = "$Port"

Write-Host "Starting TMS Agent API on http://$HostAddress`:$Port" -ForegroundColor Cyan
& $Py "tms_agent/src/api.py"
