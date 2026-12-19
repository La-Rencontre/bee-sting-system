param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PassThruArgs
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path "$PSScriptRoot\..\..").Path

$aliasMap = @{
    "-Profile"    = "--profile"
    "-Backend"    = "--backend"
    "-Device"     = "--device"
    "-EmbedPort"  = "--embed-port"
    "-RerankPort" = "--rerank-port"
    "-Threads"    = "--threads"
    "-ModelsDir"  = "--models-dir"
}

$mapped = @()
if ($PassThruArgs) {
    foreach ($tok in $PassThruArgs) {
        if ($aliasMap.ContainsKey($tok)) {
            $mapped += $aliasMap[$tok]
        } else {
            $mapped += $tok
        }
    }
}

$argsList = @("run", "python", "$PSScriptRoot\sidecar.py")
if (-not $mapped -or $mapped[0] -notin @("start", "stop", "status", "doctor", "-h", "--help")) {
    $argsList += "start"
}
if ($mapped) {
    $argsList += $mapped
}

Push-Location $repoRoot
try {
    & uv @argsList
} finally {
    Pop-Location
}
