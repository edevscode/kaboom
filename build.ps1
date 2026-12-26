<#
.SYNOPSIS
    Build standalone KABOOM executables:
    - dist\KABOOM-RestWell.exe
    - dist\KABOOM-Restart.exe
    - dist\KABOOM-WakeUp.exe
    - dist\KABOOM-Remote.exe
#>
param(
    [ValidateSet("All", "RestWell", "Restart", "WakeUp", "Remote")]
    [string]$Target = "All",
    [switch]$CreateShortcuts,
    [switch]$RemoveLegacyShortcut,
    [string]$PythonExe = "python"
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "=== Building KABOOM Suite ($Target) ===" -ForegroundColor Cyan

# Verify Python, psutil, and PyInstaller
& $PythonExe -c "import psutil, PyInstaller; print(f'psutil {psutil.__version__}, PyInstaller {PyInstaller.__version__}')"
if ($LASTEXITCODE -ne 0) {
    throw "Missing dependencies. Install with: pip install -r requirements.txt"
}

# Ensure all matching multi-resolution icons exist
$RequiredIcons = @(
    (Join-Path $PSScriptRoot "assets\rest_well.ico"),
    (Join-Path $PSScriptRoot "assets\wake_up.ico"),
    (Join-Path $PSScriptRoot "assets\restart.ico"),
    (Join-Path $PSScriptRoot "assets\kaboom.ico")
)
$MissingIcons = $RequiredIcons | Where-Object { -not (Test-Path $_) }
if ($MissingIcons.Count -gt 0) {
    Write-Host "Generating matching multi-resolution icons..."
    & $PythonExe (Join-Path $PSScriptRoot "assets\generate_icons.py")
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to generate icons."
    }
}

$BuildTargets = @()
if ($Target -eq "All" -or $Target -eq "RestWell") {
    $BuildTargets += @{
        Name = "KABOOM-RestWell"
        Spec = Join-Path $PSScriptRoot "specs\rest_well.spec"
        Exe  = Join-Path $PSScriptRoot "dist\KABOOM-RestWell.exe"
    }
}
if ($Target -eq "All" -or $Target -eq "Restart") {
    $BuildTargets += @{
        Name = "KABOOM-Restart"
        Spec = Join-Path $PSScriptRoot "specs\restart.spec"
        Exe  = Join-Path $PSScriptRoot "dist\KABOOM-Restart.exe"
    }
}
if ($Target -eq "All" -or $Target -eq "WakeUp") {
    $BuildTargets += @{
        Name = "KABOOM-WakeUp"
        Spec = Join-Path $PSScriptRoot "specs\wake_up.spec"
        Exe  = Join-Path $PSScriptRoot "dist\KABOOM-WakeUp.exe"
    }
}
if ($Target -eq "All" -or $Target -eq "Remote") {
    $BuildTargets += @{
        Name = "KABOOM-Remote"
        Spec = Join-Path $PSScriptRoot "specs\remote.spec"
        Exe  = Join-Path $PSScriptRoot "dist\KABOOM-Remote.exe"
    }
}

foreach ($Item in $BuildTargets) {
    Write-Host "`nPackaging $($Item.Name).exe with PyInstaller..." -ForegroundColor Cyan
    & $PythonExe -m PyInstaller --clean --noconfirm --distpath (Join-Path $PSScriptRoot "dist") --workpath (Join-Path $PSScriptRoot "build\$($Item.Name)") $Item.Spec
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed for $($Item.Name)."
    }
    if (-not (Test-Path $Item.Exe)) {
        throw "Expected executable not found: $($Item.Exe)"
    }
    $SizeMB = [Math]::Round((Get-Item $Item.Exe).Length / 1MB, 2)
    Write-Host "Built: $($Item.Exe) ($SizeMB MB)" -ForegroundColor Green
}

if ($CreateShortcuts) {
    $ShortcutArgs = @{}
    if ($RemoveLegacyShortcut) {
        $ShortcutArgs["RemoveLegacyShortcut"] = $true
    }
    & (Join-Path $PSScriptRoot "create_shortcuts.ps1") @ShortcutArgs
}
