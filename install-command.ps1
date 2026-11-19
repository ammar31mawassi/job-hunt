[CmdletBinding()]
param([string]$ProfilePath = $PROFILE.CurrentUserAllHosts)
$ErrorActionPreference = 'Stop'
$null = New-Item -ItemType Directory -Force (Split-Path -Parent $ProfilePath)
$old = if (Test-Path -LiteralPath $ProfilePath) { [IO.File]::ReadAllText($ProfilePath) } else { '' }
$scriptPath = (Join-Path $PSScriptRoot 'job-hunt.ps1').Replace("'", "''")
$block = "# BEGIN Local Job Hunt`r`nfunction global:job-hunt { & '$scriptPath' @args }`r`n# END Local Job Hunt"
$pattern = '(?ms)^# BEGIN Local Job Hunt\r?\n.*?^# END Local Job Hunt[^\r\n]*'
$new = if ($old -match $pattern) {
    [regex]::Replace($old, $pattern, [System.Text.RegularExpressions.MatchEvaluator]{ param($match) $block })
} else { $old.TrimEnd() + "`r`n`r`n$block`r`n" }
if ($new -ne $old) { [IO.File]::WriteAllText($ProfilePath, $new) }
Write-Host "Installed job-hunt in $ProfilePath"
