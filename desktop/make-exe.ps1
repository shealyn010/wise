# Builds desktop\dist\Wise\Wise.exe: the Electron runtime (hard links, no extra disk space) with a tiny
# resources\app that loads this folder's main.js. Electron runs resources\app automatically, so double-clicking
# Wise.exe starts the desktop pet and its Python backend exactly like "npm start". Also creates Desktop and
# Start menu shortcuts with the Wise icon. Re-run after updating Electron or moving the project.
# ASCII only on purpose: Windows PowerShell 5.1 reads BOM-less scripts in the ANSI code page.
$ErrorActionPreference = "Stop"
$desk = Split-Path -Parent $MyInvocation.MyCommand.Path
$runtime = Join-Path $desk "node_modules\electron\dist"
$out = Join-Path $desk "dist\Wise"
if (-not (Test-Path (Join-Path $runtime "electron.exe"))) { throw "Electron runtime missing: run 'npm install' in $desk first." }

if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force $out | Out-Null
$base = (Resolve-Path $runtime).Path.TrimEnd('\')
Get-ChildItem -Recurse -File $runtime | ForEach-Object {
    $rel = $_.FullName.Substring($base.Length + 1)
    if ($rel -eq "electron.exe") { $rel = "Wise.exe" }
    if ($rel -eq "resources\default_app.asar") { return }
    $target = Join-Path $out $rel
    New-Item -ItemType Directory -Force (Split-Path -Parent $target) | Out-Null
    New-Item -ItemType HardLink -Path $target -Target $_.FullName | Out-Null
}

# The app: same package name as desktop\package.json, so settings and the single-instance lock are shared.
$app = Join-Path $out "resources\app"
New-Item -ItemType Directory -Force $app | Out-Null
$mainJs = (Join-Path $desk "main.js").Replace('\', '/')
Set-Content -Encoding ascii (Join-Path $app "package.json") '{ "name": "wisp-desktop", "version": "0.1.0", "private": true, "main": "main.js" }'
Set-Content -Encoding ascii (Join-Path $app "main.js") "require('$mainJs');"

$icon = Join-Path $desk "wise.ico"
& node (Join-Path $desk "make-icon.cjs") $icon
if ($LASTEXITCODE -ne 0) { throw "icon generation failed" }

$shell = New-Object -ComObject WScript.Shell
$places = @([Environment]::GetFolderPath("Desktop"), (Join-Path ([Environment]::GetFolderPath("Programs")) ""))
foreach ($dir in $places) {
    $lnk = $shell.CreateShortcut((Join-Path $dir "Wise.lnk"))
    $lnk.TargetPath = Join-Path $out "Wise.exe"
    $lnk.WorkingDirectory = $out
    $lnk.IconLocation = "$icon,0"
    $lnk.Description = "Wise desktop companion"
    $lnk.Save()
}
Write-Output "Built $out\Wise.exe and shortcuts on the Desktop and in the Start menu."
