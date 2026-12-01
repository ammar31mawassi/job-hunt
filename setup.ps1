[CmdletBinding()]
param(
    [string]$CvRoot,
    [switch]$ApproveProfile
)

$ErrorActionPreference = 'Stop'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Install and start Docker Desktop, then rerun setup.ps1.'
}

if (-not $CvRoot) {
    $CvRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'evidence-cv'
}
$CvRoot = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($CvRoot)
if (-not (Test-Path -LiteralPath $CvRoot)) {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw 'Install Git for Windows to download Evidence CV.' }
    & git clone https://github.com/ammar31mawassi/evidence-cv.git $CvRoot
    if ($LASTEXITCODE -ne 0) { throw 'Evidence CV download failed.' }
}

$composeHelper = Join-Path $CvRoot 'compose-command.ps1'
if (-not (Test-Path -LiteralPath $composeHelper -PathType Leaf)) {
    throw 'Pass -CvRoot with the path to an Evidence CV checkout.'
}
. $composeHelper
if (-not (Test-CvDockerEngine)) { throw 'Start Docker Desktop and wait for the engine before rerunning setup.ps1.' }

$privateDir = Join-Path $CvRoot 'private'
$null = New-Item -ItemType Directory -Force -Path $privateDir
$blacklist = Join-Path $privateDir 'employer-blacklist.json'
if (-not (Test-Path -LiteralPath $blacklist)) {
    [IO.File]::WriteAllText($blacklist, '{"companies":[]}')
}

Push-Location -LiteralPath $CvRoot
try {
    Invoke-CvCompose build worker | Out-Host
    $mount = "${privateDir}:/onboarding"
    Invoke-CvCompose run --rm --no-deps -T -v $mount worker python manage.py --private /onboarding init | Out-Host
    if ($ApproveProfile) {
        foreach ($name in 'profile', 'projects') {
            $sample = Join-Path $CvRoot "examples/$name.example.json"
            $candidate = Join-Path $privateDir "$name.json"
            if ((Get-FileHash -LiteralPath $sample).Hash -eq (Get-FileHash -LiteralPath $candidate).Hash) {
                throw "Replace the example in $candidate with your own verified facts before approval."
            }
        }
        Invoke-CvCompose run --rm --no-deps -T -v $mount worker python manage.py --private /onboarding seal --approve | Out-Host
    } elseif (-not (Test-Path -LiteralPath (Join-Path $privateDir 'approval.json'))) {
        Write-Host "Review your evidence in $privateDir. See docs/getting-started.md for the profile walkthrough."
        Write-Host 'When ready, rerun setup.ps1 -ApproveProfile with the same -CvRoot if you used one.'
        return
    }

    Invoke-CvCompose run --rm --no-deps -T worker python -c "from pathlib import Path; from onboarding import validate_private; validate_private(Path('/sources'), require_seal=True)" | Out-Host
    Invoke-CvCompose up -d ollama worker | Out-Host
    $health = Wait-CvEndpoint 'http://127.0.0.1:8012/health'
    $tags = Wait-CvEndpoint 'http://127.0.0.1:11436/api/tags'
    $models = @('qwen3.5:4b', $health.model) | Select-Object -Unique
    foreach ($model in $models) {
        if ($model -notin @($tags.models | ForEach-Object { $_.name })) {
            Invoke-CvCompose exec -T ollama ollama pull $model | Out-Host
        }
    }
} finally {
    Pop-Location
}

& (Join-Path $PSScriptRoot 'install-command.ps1')
& (Join-Path $PSScriptRoot 'job-hunt.ps1') -CvRoot $CvRoot
