# Start Wisp with the DeepSeek API as its brain.
# Set the key yourself first (this script never stores it):
#   $env:DEEPSEEK_API_KEY = "sk-..."      # this window only
#   setx DEEPSEEK_API_KEY "sk-..."        # every new window (also used by scripts/dsh_delegate.py via dsh)
param(
    [int]$Port = 8765,
    [string]$Model = ""   # e.g. deepseek-v4-flash; default deepseek-v4-pro
)
if (-not $env:DEEPSEEK_API_KEY -and -not $env:WISP_LLM_API_KEY) {
    Write-Error "DEEPSEEK_API_KEY is not set. Set it first, e.g. `$env:DEEPSEEK_API_KEY = 'sk-...'"
    exit 1
}
$env:WISP_BRAIN = "deepseek"
if ($Model) { $env:WISP_LLM_MODEL = $Model }
Set-Location (Split-Path -Parent $PSScriptRoot)
& .\.venv\Scripts\python.exe -c "from wisp.app import main; main()" --port $Port
