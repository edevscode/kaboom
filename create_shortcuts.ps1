<#
.SYNOPSIS
    Create or update KABOOM Desktop shortcuts:
    - KABOOM – Rest Well
    - KABOOM – Restart
    - KABOOM – Wake Up
#>
param(
    [string]$DistDir = (Join-Path $PSScriptRoot "dist"),
    [string]$TargetDir = ([Environment]::GetFolderPath("Desktop")),
    [switch]$RemoveLegacyShortcut
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -Path $TargetDir -PathType Container)) {
    throw "Target Desktop directory does not exist: $TargetDir"
}

$EnDash = [char]0x2013
$Shell = New-Object -ComObject WScript.Shell

$Shortcuts = @(
    @{
        Name        = "KABOOM $EnDash Rest Well.lnk"
        Exe         = Join-Path $DistDir "KABOOM-RestWell.exe"
        Icon        = Join-Path $PSScriptRoot "assets\rest_well.ico"
        Description = "KABOOM - Rest Well: Snapshot workspace, clean up, and shut down Windows"
    },
    @{
        Name        = "KABOOM $EnDash Restart.lnk"
        Exe         = Join-Path $DistDir "KABOOM-Restart.exe"
        Icon        = Join-Path $PSScriptRoot "assets\restart.ico"
        Description = "KABOOM - Restart: Snapshot workspace, clean up, restart Windows, and auto-recover on login"
    },
    @{
        Name        = "KABOOM $EnDash Wake Up.lnk"
        Exe         = Join-Path $DistDir "KABOOM-WakeUp.exe"
        Icon        = Join-Path $PSScriptRoot "assets\wake_up.ico"
        Description = "KABOOM - Wake Up: Restore your previous Windows workspace"
    }
)

foreach ($Item in $Shortcuts) {
    if (-not (Test-Path -Path $Item.Exe -PathType Leaf)) {
        throw "Executable not found: $($Item.Exe). Run build.ps1 first."
    }
    $ResolvedExe = (Resolve-Path -Path $Item.Exe).Path
    $ShortcutPath = Join-Path $TargetDir $Item.Name

    $Shortcut = $Shell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $ResolvedExe
    $Shortcut.WorkingDirectory = Split-Path -Path $ResolvedExe -Parent
    # Use the embedded icon from the standalone EXE (works even if assets folder is moved)
    $Shortcut.IconLocation = "$ResolvedExe,0"
    $Shortcut.Description = $Item.Description
    $Shortcut.WindowStyle = 1
    $Shortcut.Save()

    Write-Host "Shortcut created: $ShortcutPath" -ForegroundColor Green
    Write-Host "  Target: $ResolvedExe"
}

if ($RemoveLegacyShortcut) {
    $Legacy = Join-Path $TargetDir "KABOOM - Ultimate Shutdown.lnk"
    if (Test-Path -Path $Legacy -PathType Leaf) {
        Remove-Item -Path $Legacy -Force
        Write-Host "Removed superseded legacy shortcut: $Legacy" -ForegroundColor DarkGray
    }
}
