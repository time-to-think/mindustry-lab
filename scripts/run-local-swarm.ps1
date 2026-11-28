param(
    [string]$Model = "qwen3:14b",
    [string]$ModelUrl = "http://127.0.0.1:11435/v1",
    [string]$Team = "sharded",
    [int]$MaxTurns = 20,
    [ValidateRange(256, 8192)][int]$MaxOutputTokens = 2400,
    [switch]$DryRun,
    [switch]$FastResponse,
    [switch]$PlainJson,
    [string]$CaseDb = "",
    [string]$EnvironmentId = ""
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$env:LLM_BASE_URL = $ModelUrl
$env:LLM_MODEL = $Model
$env:LLM_MAX_TOKENS = [string]$MaxOutputTokens
$env:LLM_REASONING_EFFORT = "none"
if (-not $env:RUN_DIR) { $env:RUN_DIR = Join-Path $repoRoot "runs" }
$arguments = @("-m", "mindustry_agent.swarm.runner", "--team", $Team, "--max-turns", $MaxTurns)
if (-not $PlainJson) { $arguments += "--structured-output" }
if ($DryRun) { $arguments += "--dry-run" }
if ($FastResponse) { $arguments += "--fast-response" }
if ($CaseDb) { $arguments += @("--case-db", $CaseDb) }
if ($EnvironmentId) { $arguments += @("--environment-id", $EnvironmentId) }

Push-Location $repoRoot
try {
    & python @arguments
    if ($LASTEXITCODE -ne 0) { throw "Swarm exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
