$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
Push-Location $repoRoot
try {
    & uv run python "$PSScriptRoot\sidecar.py" stop
} finally {
    Pop-Location
}
