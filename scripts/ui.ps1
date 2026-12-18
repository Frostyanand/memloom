param([Parameter(ValueFromRemainingArguments = $true)]$Rest)
. "$PSScriptRoot\common.ps1"
$venvPy = Join-Path $script:ModuleDir '.venv\Scripts\python.exe'
& $venvPy -m memfab.cli ui-code --open @Rest
exit $LASTEXITCODE
