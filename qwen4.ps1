$qwen4Config = Join-Path $PSScriptRoot 'private/qwen4.json'
$qwen4State = Join-Path $PSScriptRoot 'state'
$qwen4Process = Join-Path $qwen4State 'qwen4-process.json'

function Get-HuntQwen4Process {
    if (!(Test-Path -LiteralPath $qwen4Process)) { return }
    $saved = Get-Content -LiteralPath $qwen4Process -Raw | ConvertFrom-Json
    $process = Get-Process -Id $saved.process_id -ErrorAction SilentlyContinue
    if ($process -and $process.Path -eq $saved.executable -and
        $process.StartTime.ToUniversalTime().Ticks -eq [long]$saved.started_ticks) { return $process }
}

function Stop-HuntQwen4 {
    $process = Get-HuntQwen4Process
    if ($process) { Stop-Process -InputObject $process }
    if (Test-Path -LiteralPath $qwen4Process) { Remove-Item -LiteralPath $qwen4Process }
}

function Start-HuntQwen4([hashtable]$Settings) {
    $key = $Settings['QWEN4_CRITIC_KEY']
    if (!$key -or ($Settings['HUNT_MODEL_PROVIDER'] -and $Settings['HUNT_MODEL_PROVIDER'] -ne 'ollama')) { return }
    try {
        if ($key -notmatch '^[a-f0-9]{64}$') { throw 'Use a 64-digit hexadecimal QWEN4_CRITIC_KEY in .env.' }
        $config = Get-Content -LiteralPath $qwen4Config -Raw | ConvertFrom-Json
        if (![IO.Path]::IsPathRooted($config.executable) -or ![IO.File]::Exists($config.executable) -or
            [IO.Path]::GetFileName($config.executable) -ne 'llama-server.exe' -or
            ![IO.Path]::IsPathRooted($config.model) -or ![IO.File]::Exists($config.model) -or
            [IO.Path]::GetExtension($config.model) -ne '.gguf' -or $config.device -notmatch '^[a-zA-Z0-9_-]+$') {
            throw 'Check the absolute executable and model paths and the device in private/qwen4.json.'
        }
        $gpuLayers = [int]$config.gpu_layers
        if ($gpuLayers -lt 0) { throw 'Set gpu_layers to a nonnegative integer in private/qwen4.json.' }
        $process = Get-HuntQwen4Process
        if (!$process) {
            $keyFile = Join-Path $qwen4State 'qwen4.key'
            [IO.File]::WriteAllText($keyFile, "$key`n")
            $serverArgs = @('--host', '127.0.0.1', '--port', '18244', '--alias', 'job-hunt-qwen4',
                '--model', ('"' + $config.model + '"'), '--device', $config.device, '--n-gpu-layers', "$gpuLayers",
                '--ctx-size', '16384', '--parallel', '1', '--batch-size', '512', '--ubatch-size', '256', '--threads', '6',
                '--reasoning', 'off', '--override-tensor', 'per_layer_token_embd.weight=CPU',
                '--sleep-idle-seconds', '120', '--api-key-file', ('"' + $keyFile + '"'), '--no-webui')
            $process = Start-Process -FilePath $config.executable -ArgumentList $serverArgs -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput (Join-Path $qwen4State 'qwen4-server.log') `
                -RedirectStandardError (Join-Path $qwen4State 'qwen4-server-error.log')
            @{ process_id = $process.Id; executable = $config.executable
               started_ticks = [string]$process.StartTime.ToUniversalTime().Ticks } | ConvertTo-Json |
                Set-Content -LiteralPath $qwen4Process
            Write-Host 'Loading Qwen 4 for borderline reviews...'
        }
        $deadline = (Get-Date).AddSeconds(60)
        do {
            if ($process.HasExited) { throw 'llama-server exited. Check state/qwen4-server-error.log.' }
            try {
                $models = Invoke-RestMethod -Uri 'http://127.0.0.1:18244/v1/models' `
                    -Headers @{Authorization="Bearer $key"} -TimeoutSec 3
                if ($models.data.id -contains 'job-hunt-qwen4') { return }
            } catch {
                if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 401) {
                    throw 'Qwen 4 rejected its key. Check the saved key or restart Job Hunt after changing it.'
                }
            }
            Start-Sleep -Seconds 2
        } until ((Get-Date) -gt $deadline)
        throw 'Qwen 4 did not report ready within 60 seconds. Check state/qwen4-server-error.log.'
    } catch {
        Write-Warning "Qwen 4 second look unavailable. $($_.Exception.Message) Ollama screening can continue."
    }
}
