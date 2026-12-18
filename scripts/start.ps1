. "$PSScriptRoot\common.ps1"
$h = Get-Health
if ($h -and $h.ok) { Write-Host "memory-fabric already running (v$($h.version))"; exit 0 }
$log = Join-Path $script:Workspace 'logs\memfab-api.log'
$venvPy = Join-Path $script:ModuleDir '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) { Write-Host "Not set up. Run SETUP.bat first."; exit 1 }
$p = Start-Process -FilePath $venvPy -ArgumentList @('-m', 'memfab.cli', 'serve') -WorkingDirectory $script:ModuleDir `
    -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError (Join-Path $script:Workspace 'logs\memfab-api.err.log')
Set-Content -Path (Join-Path $script:Workspace 'logs\memfab-api.pid') -Value $p.Id
$ok = $false
for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Milliseconds 500
    $h = Get-Health
    if ($h -and $h.ok) { $ok = $true; break }
    if ($p.HasExited) { break }
}
if ($ok) { Write-Host "memory-fabric up on http://127.0.0.1:11442 (pid $($p.Id))"; exit 0 }
Write-Host "memory-fabric failed to start; see $log"
exit 1
