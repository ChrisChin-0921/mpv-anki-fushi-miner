param(
    [Parameter(Mandatory = $true, HelpMessage = 'MPV or mpv.net config directory (e.g. D:\mpv.net\portable_config or %APPDATA%\mpv)')]
    [string]$Target
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path

if (-not (Test-Path $Target)) {
    New-Item -ItemType Directory -Path $Target -Force | Out-Null
}

$ScriptsTarget = Join-Path $Target "scripts"
$ToolsTarget = Join-Path $ScriptsTarget "sub_and_cover_tools"
$OptsTarget = Join-Path $Target "script-opts"

New-Item -ItemType Directory -Path $ToolsTarget -Force | Out-Null
New-Item -ItemType Directory -Path $OptsTarget -Force | Out-Null

# 1. Copy Lua scripts & Python helpers
Copy-Item -Force (Join-Path $RepoRoot "scripts\subtitle-lines.lua") (Join-Path $ScriptsTarget "subtitle-lines.lua")
Copy-Item -Force (Join-Path $RepoRoot "scripts\fushi_bridge.lua") (Join-Path $ScriptsTarget "fushi_bridge.lua")
Copy-Item -Force (Join-Path $RepoRoot "scripts\sub_and_cover_tools\extract_sub_lines.py") (Join-Path $ToolsTarget "extract_sub_lines.py")
Copy-Item -Force (Join-Path $RepoRoot "scripts\sub_and_cover_tools\shift_sub_delay.py") (Join-Path $ToolsTarget "shift_sub_delay.py")
Copy-Item -Force (Join-Path $RepoRoot "scripts\sub_and_cover_tools\fushi_miner.py") (Join-Path $ToolsTarget "fushi_miner.py")

# 2. Create user config only if absent (never overwrite user customization)
$UserConf = Join-Path $OptsTarget "fushi_bridge.conf"
if (-not (Test-Path $UserConf)) {
    Copy-Item (Join-Path $RepoRoot "script-opts\fushi_bridge.example.conf") $UserConf
    Write-Host "[Created] $UserConf (edit deck/model or Fushi path if needed)" -ForegroundColor Green
} else {
    Write-Host "[Kept] Existing $UserConf preserved" -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Installation complete! Your existing mpv.conf and input.conf were NOT modified." -ForegroundColor Cyan
Write-Host "Recommended keybindings to add to your input.conf:"
Write-Host "  Ctrl+f        script-binding subtitle_lines/list_subtitles"
Write-Host "  Ctrl+Shift+f  script-binding subtitle_lines/list_secondary_subtitles"
Write-Host "  F8            script-message fushi-silent-mine"
Write-Host "  F9            script-message fushi-pick-mine"
