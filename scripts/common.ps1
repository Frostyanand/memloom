# Shared environment for every memory-fabric script: portable uv, module-local Python/venv/cache. No global installs.
param([switch]$RunTests, [Parameter(ValueFromRemainingArguments = $true)]$Rest)
$ErrorActionPreference = 'Stop'
$script:ModuleDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$fabric = Join-Path $script:ModuleDir '..\..' 
$script:FabricRoot = $null
if (Test-Path (Join-Path $fabric 'core')) { $script:FabricRoot = (Resolve-Path $fabric).Path }

if ($script:FabricRoot) {
    $script:Uv = Join-Path $script:FabricRoot 'core\toolchain\uv.exe'
    $script:Workspace = Join-Path $script:FabricRoot 'workspaces\memory-fabric'
} else {
    $script:Uv = if ($env:MEMFAB_UV) { $env:MEMFAB_UV } else { (Get-Command uv -ErrorAction SilentlyContinue).Source }
    $script:Workspace = Join-Path $script:ModuleDir 'workspace'
}
if ($env:MEMFAB_WORKSPACE) { $script:Workspace = $env:MEMFAB_WORKSPACE }
if (-not $script:Uv -or -not (Test-Path $script:Uv)) { throw "uv not found. Fabric mode uses core\toolchain\uv.exe; standalone: set MEMFAB_UV to a uv.exe path." }

$env:UV_PYTHON_INSTALL_DIR = Join-Path $script:ModuleDir '.python'
$env:UV_PROJECT_ENVIRONMENT = Join-Path $script:ModuleDir '.venv'
$env:UV_CACHE_DIR = Join-Path $script:ModuleDir '.uv-cache'
$env:UV_PYTHON_PREFERENCE = if ($env:MEMFAB_ALLOW_SYSTEM_PYTHON) { 'system' } else { 'only-managed' }
$env:PYTHONUTF8 = '1'
$env:MEMFAB_WORKSPACE = $script:Workspace
New-Item -ItemType Directory -Force -Path $script:Workspace, (Join-Path $script:Workspace 'logs'), (Join-Path $script:ModuleDir 'logs') | Out-Null

function Invoke-Memfab { param([string[]]$Args2) & $script:Uv run --no-sync --project $script:ModuleDir memfab @Args2; return $LASTEXITCODE }
[System.Net.WebRequest]::DefaultWebProxy = $null   # Windows PowerShell 5.1 spends ~2 s per local call on proxy auto-detection
function Get-Health { try { Invoke-RestMethod -Uri 'http://127.0.0.1:11442/health' -TimeoutSec 2 } catch { $null } }

if ($RunTests) {
    & $script:Uv run --project $script:ModuleDir pytest @Rest
    exit $LASTEXITCODE
}
