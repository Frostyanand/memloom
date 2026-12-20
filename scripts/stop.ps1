. "$PSScriptRoot\common.ps1"
$pidFile = Join-Path $script:Workspace 'logs\memfab-api.pid'
$tokenFile = Join-Path $script:Workspace 'clients\ui.token'
$h = Get-Health
if ($h -and (Test-Path $tokenFile)) {
    try {
        Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:11442/v1/admin/shutdown' -Headers @{ Authorization = "Bearer $((Get-Content $tokenFile -Raw).Trim())" } -TimeoutSec 5 | Out-Null
    } catch { }
    for ($i = 0; $i -lt 20; $i++) { Start-Sleep -Milliseconds 500; if (-not (Get-Health)) { break } }
}
if (Get-Health) {
    if (Test-Path $pidFile) { $pid2 = [int](Get-Content $pidFile -Raw); taskkill /PID $pid2 /T /F 2>$null | Out-Null }
}
if (Get-Health) {
    try {
        foreach ($c in (Get-NetTCPConnection -LocalPort 11442 -State Listen -ErrorAction SilentlyContinue)) {
            if ($c.OwningProcess -gt 0) { taskkill /PID $c.OwningProcess /T /F 2>$null | Out-Null }
        }
    } catch { }
}
if (-not (Get-Health)) { Write-Host "memory-fabric stopped"; Remove-Item $pidFile -ErrorAction SilentlyContinue; exit 0 }
Write-Host "memory-fabric still answering on 11442"; exit 1
