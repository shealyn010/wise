# No dependency installation. Own the llama-server child and stop it even if evals fail.
[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$taskRoot = Split-Path $PSScriptRoot -Parent
$taskOut = Join-Path $taskRoot 'data\step3-evals'
New-Item -ItemType Directory -Path $taskOut -Force | Out-Null
$taskStatus = [ordered]@{ started = (Get-Date -Format o); local = 'not_run'; routed = 'not_run'; reason = ''; stopped = $true }
$taskServer = $null
$taskOldKey = $env:DEEPSEEK_API_KEY
$taskOldOffline = $env:UV_OFFLINE
$taskOldNoSync = $env:UV_NO_SYNC
$taskOldLocation = Get-Location
try {
    Set-Location $taskRoot
    $env:UV_OFFLINE = '1'
    $env:UV_NO_SYNC = '1'
    $env:DEEPSEEK_API_KEY = [Environment]::GetEnvironmentVariable('DEEPSEEK_API_KEY', 'Machine')
    if (Get-Process -Name llama-server -ErrorAction SilentlyContinue) {
        $taskStatus.reason = 'An existing llama-server was found; left untouched. Stop it manually before rerunning.'
        return
    }
    $taskListening = $false
    try {
        Invoke-RestMethod 'http://127.0.0.1:8080/health' -TimeoutSec 2 | Out-Null
        $taskListening = $true
    } catch { }
    if ($taskListening) {
        $taskStatus.reason = 'An existing service is listening on port 8080; left untouched.'
        return
    }
    $taskServer = Start-Process -FilePath 'D:\models\llama.cpp\b12399\bin\llama-server.exe' -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $taskOut 'llama.stdout.log') -RedirectStandardError (Join-Path $taskOut 'llama.stderr.log') `
        -ArgumentList '-m "D:\models\qwen3.6-35b-a3b-apex-mtp\Qwen3.6-35B-A3B-APEX-MTP-I-Compact.gguf" --host 127.0.0.1 --port 8080 --no-mmproj --fit on --fit-target 1024 -c 32768 -np 1 -fa on -ctk q8_0 -ctv q8_0 --threads 8 --reasoning-budget 8192 --jinja --load-mode none --spec-type draft-mtp --spec-draft-n-max 2 -b 2048 -ub 2048'
    $taskStatus.stopped = $false
    $taskReady = $false
    $taskDeadline = (Get-Date).AddSeconds(60)
    while ((Get-Date) -lt $taskDeadline) {
        $taskServer.Refresh()
        if ($taskServer.HasExited) {
            $taskStatus.reason = 'llama-server exited during startup. See llama.stderr.log.'
            break
        }
        try {
            $taskHealth = Invoke-RestMethod 'http://127.0.0.1:8080/health' -TimeoutSec 1
            if ($taskHealth.status -eq 'ok') { $taskReady = $true; break }
        } catch { }
        Start-Sleep -Milliseconds 300
    }
    if (-not $taskReady) {
        if (-not $taskStatus.reason) { $taskStatus.reason = 'llama-server was not healthy within 60 seconds.' }
        $taskStatus.local = 'skipped'
        $taskStatus.routed = 'skipped'
        Write-Output $taskStatus.reason
        Get-Content -LiteralPath (Join-Path $taskOut 'llama.stderr.log') -Tail 25
        return
    }
    Write-Output 'llama-server ready. Running local evals.'
    uv run python -m evals.run --brain local --set all
    $taskStatus.local = "exit_$LASTEXITCODE"
    if ([string]::IsNullOrEmpty($env:DEEPSEEK_API_KEY)) {
        $taskStatus.routed = 'skipped'
        $taskStatus.reason = 'Machine DEEPSEEK_API_KEY is absent.'
    } else {
        Write-Output 'Running routed evals (Machine API key loaded without displaying it).'
        uv run python -m evals.run --brain routed --set all
        $taskStatus.routed = "exit_$LASTEXITCODE"
    }
} catch {
    $taskStatus.reason = 'PowerShell startup/evaluation failed (' + $_.Exception.GetType().Name + ').'
    Write-Output $taskStatus.reason
} finally {
    if ($null -ne $taskServer) {
        $taskServer.Refresh()
        if (-not $taskServer.HasExited) {
            Stop-Process -Id $taskServer.Id -Force
            $taskServer.WaitForExit(10000) | Out-Null
        }
        $taskServer.Refresh()
        $taskStatus.stopped = $taskServer.HasExited
    }
    $env:DEEPSEEK_API_KEY = $taskOldKey
    $env:UV_OFFLINE = $taskOldOffline
    $env:UV_NO_SYNC = $taskOldNoSync
    Set-Location $taskOldLocation
    $taskStatus | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $taskOut 'status.json') -Encoding utf8
    Write-Output ('Run status: ' + (Join-Path $taskOut 'status.json'))
    Write-Output ('Owned llama-server stopped: ' + $taskStatus.stopped)
}
