. "$PSScriptRoot\common.ps1"
Write-Host "memory-fabric SETUP ($(if ($script:FabricRoot) {'fabric'} else {'standalone'}) mode)"
Write-Host "  workspace: $script:Workspace"
& $script:Uv sync --project $script:ModuleDir --python 3.12 --extra onnx
if ($LASTEXITCODE -ne 0) { Write-Host "uv sync failed"; exit 1 }
& $script:Uv run --no-sync --project $script:ModuleDir memfab migrate
if ($LASTEXITCODE -ne 0) { exit 1 }
& $script:Uv run --no-sync --project $script:ModuleDir memfab setup
if ($LASTEXITCODE -ne 0) { exit 1 }
Write-Host ""
Write-Host "Optional next step: run 'memfab vault init' to initialize the encrypted Buddy Vault with your own recovery passphrase."
& $script:Uv run --no-sync --project $script:ModuleDir memfab doctor
exit 0
