param(
    [int]$EmbedPort = 18081,
    [int]$RerankPort = 18082,
    [string]$Device = "auto",
    [string]$ModelsDir = "",
    [string]$Profile = "full"
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path "$PSScriptRoot\..\..").Path
$argsList = @("run", "python", "$PSScriptRoot\sidecar.py", "start", "--profile", $Profile, "--device", $Device, "--embed-port", "$EmbedPort", "--rerank-port", "$RerankPort")
if ($ModelsDir -ne "") {
    $argsList += @("--models-dir", $ModelsDir)
}
Push-Location $repoRoot
try {
    & uv @argsList
} finally {
    Pop-Location
}
