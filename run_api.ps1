# Start the TMS Flask API on port 5001 (default).
# If port 5001 is taken by the old Docker container, stop it first:
#   docker stop tmschat-flask-con

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$port = if ($env:TMS_API_PORT) { $env:TMS_API_PORT } else { "5001" }
$docker = docker ps --filter "publish=5001" --format "{{.Names}}" 2>$null
if ($docker) {
    Write-Host "WARNING: Docker container '$docker' is already bound to port 5001." -ForegroundColor Yellow
    Write-Host "Stop it first so this local API receives traffic:" -ForegroundColor Yellow
    Write-Host "  docker stop $docker" -ForegroundColor Cyan
    Write-Host ""
}

$env:TMS_API_PORT = $port
Write-Host "Starting TMS API on http://127.0.0.1:$port ..." -ForegroundColor Green
& ".\.venv\Scripts\python.exe" "src\api.py"
