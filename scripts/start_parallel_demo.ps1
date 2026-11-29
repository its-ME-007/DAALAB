# Start a native heterogeneous cluster (CPU workers pinned to 1/2/4 cores + the
# GPU worker if CUDA is available), the scheduler/coordinator, and open the
# parallel-scheduling dashboard. Stop with:  python scripts/local_cluster.py down
# (and close the scheduler window).

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

Write-Host "[CAPS] Starting workers..." -ForegroundColor Cyan
$out = python scripts/local_cluster.py up
$out | Write-Host
$line = $out | Where-Object { $_ -like "WORKER_URLS=*" } | Select-Object -Last 1
if (-not $line) { throw "Workers did not start; see logs/worker-*.log" }
$env:WORKER_URLS = $line.Substring("WORKER_URLS=".Length)

Write-Host "[CAPS] Starting scheduler on :8000 ..." -ForegroundColor Cyan
Start-Process powershell -ArgumentList "-NoExit", "-Command", "`$env:WORKER_URLS='$($env:WORKER_URLS)'; Set-Location '$root'; python -m scheduler.scheduler_server"

for ($i = 0; $i -lt 40; $i++) {
    try { Invoke-RestMethod http://localhost:8000/api/health -TimeoutSec 1 | Out-Null; break } catch { Start-Sleep -Milliseconds 500 }
}
Start-Process "http://localhost:8000/parallel"
Write-Host "[CAPS] Dashboard: http://localhost:8000/parallel" -ForegroundColor Green
