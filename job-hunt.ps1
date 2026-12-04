[CmdletBinding()]
param(
    [string]$CvRoot,
    [switch]$Status,
    [switch]$StatusRaw,
    [switch]$Doctor,
    [switch]$Scan,
    [switch]$Process,
    [switch]$Stop,
    [switch]$EnableEmail,
    [switch]$DisableEmail,
    [int]$Dismiss,
    [ValidateRange(1,2147483647)]
    [int]$Prepare,
    [string]$BlockCompany
)
$ErrorActionPreference = 'Stop'
$settingsFile = Join-Path $PSScriptRoot 'private/preferences.json'
$envFile = Join-Path $PSScriptRoot '.env'
$api = 'http://127.0.0.1:8024'
. (Join-Path $PSScriptRoot 'qwen4.ps1')

function Invoke-HuntCompose {
    & docker compose --project-directory $PSScriptRoot --env-file $envFile -f (Join-Path $PSScriptRoot 'compose.yaml') @args
    if ($LASTEXITCODE -ne 0) { throw "Job Hunt Docker Compose failed with exit code $LASTEXITCODE." }
}

function Read-HuntEnv {
    $values = @{}
    foreach ($line in Get-Content -LiteralPath $envFile) {
        if ($line -match '^([A-Z_][A-Z0-9_]*)=(.*)$') { $values[$matches[1]] = $matches[2].Trim("'") }
    }
    return $values
}

function Invoke-HuntApi([string]$Route, [string]$Method = 'Get', [int]$Timeout = 20) {
    $key = (Read-HuntEnv)['HUNT_TOKEN']
    Invoke-RestMethod -Uri "$api$Route" -Method $Method -Headers @{'X-Hunt-Token'=$key} -TimeoutSec $Timeout
}

function Save-HuntPreferences($Value) {
    $temporary = "$settingsFile.tmp"
    [IO.File]::WriteAllText($temporary, ($Value | ConvertTo-Json -Depth 16))
    Move-Item -LiteralPath $temporary -Destination $settingsFile -Force
}

if ($EnableEmail -or $DisableEmail -or $BlockCompany) {
    if (-not (Test-Path -LiteralPath $settingsFile)) { throw 'Run job-hunt once to create private preferences.' }
    $privateConfig = Get-Content -LiteralPath $settingsFile -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($EnableEmail -or $DisableEmail) { $privateConfig.send_email = [bool]$EnableEmail }
    if ($BlockCompany) {
        $privateConfig.blocked_companies = @(@($privateConfig.blocked_companies) + $BlockCompany | Select-Object -Unique)
    }
    Save-HuntPreferences $privateConfig
    if ($EnableEmail -or $DisableEmail) { Write-Host "Job Hunt email enabled = $($privateConfig.send_email)" }
    if ($BlockCompany) { Write-Host 'Employer added to private exclusions.' }
    return
}

if ($Status -or $StatusRaw -or $Doctor -or $Scan -or $Process -or $Dismiss -or $Prepare -or $Stop) {
    if ($Status -and !$StatusRaw -and !(Test-Path -LiteralPath $envFile)) {
        return 'Job Hunt has not been set up. Run job-hunt to start it.'
    }
    if (-not (Test-Path -LiteralPath $envFile)) { throw 'Run job-hunt once to initialize local services.' }
    if ($StatusRaw) { return Invoke-HuntApi '/status' }
    if ($Status) {
        try {
            $snapshot = Invoke-HuntApi '/status' -Timeout 5
        } catch {
            if ($_.Exception.Response) { throw }
            return 'Job Hunt status is unavailable. Run job-hunt to start the service.'
        }
        . (Join-Path $PSScriptRoot 'status.ps1')
        return Format-HuntStatus $snapshot
    }
    if ($Doctor) { return Invoke-HuntApi '/doctor' -Timeout 50 }
    if ($Scan) { return Invoke-HuntApi '/run/scan' 'Post' }
    if ($Process) { return Invoke-HuntApi '/run/process' 'Post' }
    if ($Dismiss) { return Invoke-HuntApi "/jobs/$Dismiss/dismiss" 'Post' }
    if ($Prepare) {
        try {
            $job = Invoke-HuntApi "/jobs/$Prepare/prepare" 'Post'
        } catch {
            $message = $_.ErrorDetails.Message
            if ($message) {
                $detail = ($message | ConvertFrom-Json -ErrorAction SilentlyContinue).detail
                if ($detail) { throw $detail }
            }
            throw
        }
        "Job Hunt #$($job.id) | $($job.company) | $($job.title)"
        switch ($job.status) {
            'requested' { 'Application packet requested. Job Hunt will recheck the posting before preparing your CV.' }
            'qualified' { 'Waiting for CV preparation.' }
            'cv' { 'Preparing your CV.' }
            'ready' { 'Application packet ready. Check the delivery queue.' }
            'sent' { 'Application packet already emailed.' }
            default { "Delivery status $($job.status). Check job-hunt -Status." }
        }
        return
    }
    Invoke-HuntCompose stop
    Stop-HuntQwen4
    return
}

if (-not $CvRoot) {
    if (Test-Path -LiteralPath $envFile) { $CvRoot = (Read-HuntEnv)['CV_ROOT'] }
    else { $CvRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'evidence-cv' }
}
$CvRoot = (Resolve-Path -LiteralPath $CvRoot).Path
if (-not (Test-Path -LiteralPath (Join-Path $CvRoot 'compose-command.ps1'))) {
    throw 'Set -CvRoot to an initialized Evidence CV checkout.'
}
$null = New-Item -ItemType Directory -Force (Join-Path $PSScriptRoot 'state'),(Split-Path -Parent $settingsFile)
if (-not (Test-Path -LiteralPath $envFile)) {
    $random = [byte[]]::new(32)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($random) } finally { $rng.Dispose() }
    $token = -join ($random | ForEach-Object { $_.ToString('x2') })
    $unixPath = $CvRoot.Replace('\','/')
    [IO.File]::WriteAllText($envFile, "CV_ROOT='$unixPath'`nHUNT_TOKEN=$token`n")
} elseif ((Read-HuntEnv)['CV_ROOT'].Replace('/','\') -ne $CvRoot) {
    throw 'The saved CV_ROOT differs from -CvRoot. Update the ignored .env to move the integration.'
}
if (-not (Test-Path -LiteralPath $settingsFile)) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'preferences.example.json') -Destination $settingsFile
    Write-Host 'Created private/preferences.json with email in preview mode.'
}

Push-Location $CvRoot
try {
    # Start the shared PDF worker and Ollama without bringing up the legacy daily digest.
    . (Join-Path $CvRoot 'compose-command.ps1')
    if (-not (Test-CvDockerEngine)) {
        $desktop = Join-Path $env:ProgramFiles 'Docker/Docker/Docker Desktop.exe'
        if (-not (Test-Path -LiteralPath $desktop)) { throw 'Install and start Docker Desktop.' }
        Start-Process -FilePath $desktop -WindowStyle Hidden
        Write-Host 'Waiting for Docker Desktop...'
        $deadline = (Get-Date).AddMinutes(3)
        do {
            Start-Sleep -Seconds 3
            $ready = Test-CvDockerEngine
        } until ($ready -or (Get-Date) -gt $deadline)
        if (-not $ready) { throw 'Docker Desktop did not become ready.' }
    }
    $cvArgs = @('compose','--project-directory',$CvRoot,'-f',(Join-Path $CvRoot 'compose.yaml'))
    if (Test-Path -LiteralPath (Join-Path $CvRoot 'compose.local.yaml')) {
        $cvArgs += @('-f',(Join-Path $CvRoot 'compose.local.yaml'))
    }
    & docker @cvArgs up -d ollama worker | Out-Host
    if ($LASTEXITCODE -ne 0) { throw 'Evidence CV startup failed.' }
    $null = Wait-CvEndpoint 'http://127.0.0.1:8012/health'
} finally { Pop-Location }

Invoke-HuntCompose up -d | Out-Host
$null = Wait-CvEndpoint "$api/health"
$null = Wait-CvEndpoint 'http://127.0.0.1:5684/healthz'
$workflow = Join-Path $PSScriptRoot 'n8n/job-hunt.json'
$marker = Join-Path $PSScriptRoot 'state/workflow.sha256'
$hash = (Get-FileHash -LiteralPath $workflow).Hash
$published = $false
if ((Test-Path -LiteralPath $marker) -and (Get-Content -LiteralPath $marker -Raw).Trim() -eq $hash) {
    $activeWorkflows = Invoke-HuntCompose exec -T n8n n8n list:workflow --active=true
    $published = [bool]($activeWorkflows -match '^localJobHuntV1\|')
}
if (-not $published) {
    Invoke-HuntCompose exec -T n8n n8n import:workflow --input=/workflow-import/job-hunt.json | Out-Host
    Invoke-HuntCompose exec -T n8n n8n publish:workflow --id=localJobHuntV1 | Out-Host
    Invoke-HuntCompose restart n8n | Out-Host
    $null = Wait-CvEndpoint 'http://127.0.0.1:5684/healthz'
    Set-Content -LiteralPath $marker -Value $hash
}
Start-HuntQwen4 (Read-HuntEnv)
$result = Invoke-HuntApi '/doctor' -Timeout 50
$run = Invoke-HuntApi '/run/scan' 'Post'
Write-Host "Job Hunt started. Sources $($result.source_count) | email $($result.gmail) | n8n http://127.0.0.1:5684"
if ($result.qwen4_second_look -ne 'disabled') { Write-Host "Qwen 4 second look $($result.qwen4_second_look)." }
Write-Host "Scan $($run.status). Run job-hunt -Status to check the queue."
