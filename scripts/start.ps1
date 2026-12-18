. "$PSScriptRoot\common.ps1"
$h = Get-Health
if ($h -and $h.ok) { Write-Host "memory-fabric already running (v$($h.version))"; exit 0 }
$log = Join-Path $script:Workspace 'logs\memfab-api.log'
$venvPy = Join-Path $script:ModuleDir '.venv\Scripts\python.exe'
if (-not (Test-Path $venvPy)) { Write-Host "Not set up. Run SETUP.bat first."; exit 1 }
# Launch through WMI, NOT Start-Process: Start-Process lets the daemon inherit this script's stdout/stderr pipes, so a caller
# that waits for START.bat to finish (Jarvis Core, a terminal tool) is held until the server exits (measured: 36 s).
$err = Join-Path $script:Workspace 'logs\memfab-api.err.log'
$si = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
    CommandLine = "cmd.exe /d /c `"set PYTHONUTF8=1&& set `"MEMFAB_WORKSPACE=$($script:Workspace)`"&& `"$venvPy`" -m memfab.cli serve 1>>`"$log`" 2>>`"$err`"`""
    CurrentDirectory = $script:ModuleDir; ProcessStartupInformation = $si }
if ($r.ReturnValue -ne 0) { Write-Host "could not launch memory-fabric (WMI code $($r.ReturnValue))"; exit 1 }
$launcherPid = [int]$r.ProcessId
$ok = $false
for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Milliseconds 500
    $h = Get-Health
    if ($h -and $h.ok) { $ok = $true; break }
    if (-not (Get-Process -Id $launcherPid -ErrorAction SilentlyContinue)) { break }
}
if ($ok) { Write-Host "memory-fabric up on http://127.0.0.1:11442 (launcher pid $launcherPid; the server writes its own pid to logs\memfab-api.pid)"; exit 0 }
Write-Host "memory-fabric failed to start; see $log"
exit 1
