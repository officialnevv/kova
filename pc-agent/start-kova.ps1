# Launch Kova PC Agent silently in the background (no lingering console window).
param(
    [string]$BrainUrl = $env:KOVA_BRAIN_URL,
    [string]$ModelsDir = $env:KOVA_MODELS_DIR,
    [string]$ControlBind = $env:KOVA_PC_CONTROL_BIND
)

$ErrorActionPreference = "Stop"
$exe = Join-Path $PSScriptRoot "target\release\pc-agent.exe"

if (-not (Test-Path $exe)) {
    Write-Host "Release binary not found; building pc-agent..."
    Push-Location $PSScriptRoot
    cargo build --release
    Pop-Location
}

if ($BrainUrl)    { $env:KOVA_BRAIN_URL = $BrainUrl }
if ($ModelsDir)   { $env:KOVA_MODELS_DIR = $ModelsDir }
if ($ControlBind) { $env:KOVA_PC_CONTROL_BIND = $ControlBind }

Start-Process -FilePath $exe -WindowStyle Hidden
Write-Host "Kova PC Agent started in system tray (Alt+Space for Quick Ask)."
