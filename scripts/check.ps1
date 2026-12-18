. "$PSScriptRoot\common.ps1"
& $script:Uv run --no-sync --project $script:ModuleDir memfab doctor
exit $LASTEXITCODE
