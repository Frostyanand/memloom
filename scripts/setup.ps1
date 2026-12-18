. "$PSScriptRoot\common.ps1"
Write-Host "memory-fabric SETUP ($(if ($script:FabricRoot) {'fabric'} else {'standalone'}) mode)"
Write-Host "  workspace: $script:Workspace"
& $script:Uv sync --project $script:ModuleDir --python 3.12
if ($LASTEXITCODE -ne 0) { Write-Host "uv sync failed"; exit 1 }
& $script:Uv run --no-sync --project $script:ModuleDir memfab migrate
if ($LASTEXITCODE -ne 0) { exit 1 }
& $script:Uv run --no-sync --project $script:ModuleDir memfab setup
if ($LASTEXITCODE -ne 0) { exit 1 }
Write-Host ""
Write-Host "Not done yet (later phases): ONNX embedder/reranker + Ollama observer models (Phase 2), vault key + recovery kit (Phase 5)."
& $script:Uv run --no-sync --project $script:ModuleDir memfab doctor
exit 0
