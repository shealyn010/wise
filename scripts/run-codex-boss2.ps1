# Hand the background-browser job reading (background browser for Boss job listings) to Codex with gpt-6.1-sol.
# Same mode as earlier Codex hand-offs on this machine (its Windows sandbox would force read-only).
# This file is ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less scripts as the ANSI code page,
# which garbles non-ASCII text. The (Chinese) prompt lives in docs/codex-boss2-prompt.md and is read as UTF-8.
$repo = "D:\PythonProject\muse-clone"
$prompt = Get-Content -Raw -Encoding UTF8 (Join-Path $repo "docs\codex-boss2-prompt.md")
$log = Join-Path $repo "data\codex-boss2.log"
New-Item -ItemType Directory -Force (Join-Path $repo "data") | Out-Null
Set-Location $repo
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$OutputEncoding = [Text.Encoding]::UTF8
$prompt | & "$env:APPDATA\npm\codex.cmd" exec -m gpt-6.1-sol --dangerously-bypass-approvals-and-sandbox --skip-git-repo-check -C $repo - 2>&1 |
    Tee-Object -FilePath $log
