param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
. "$PSScriptRoot\common.ps1"
if (-not $Rest -and -not $env:MEMFAB_CLIENT) { $Rest = @('--client', 'master') }
$venvPy = Join-Path $script:ModuleDir '.venv\Scripts\python.exe'
& $venvPy -m memfab.mcp_server @Rest
exit $LASTEXITCODE
