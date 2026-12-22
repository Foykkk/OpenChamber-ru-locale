<#
.SYNOPSIS
Close and reopen the installed OpenChamber application.

.DESCRIPTION
By default this script does not touch settings, projects, sessions, databases,
or installation files. With -RepairDesktopProjectStore it backs up and repairs
the desktop project store from the local settings after all processes exit.

.PARAMETER NoForce
Do not force-close processes that remain after the graceful wait.
#>
[CmdletBinding()]
param(
    [int]$GraceSeconds = 10,
    [int]$StartDelaySeconds = 2,
    [string]$AfterScript = '',
    [string[]]$AfterArguments = @(),
    [string]$ContinuationLog = '',
    [switch]$RepairDesktopProjectStore,
    [switch]$NoForce
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$exe = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\OpenChamber.exe'
$processPattern = '^OpenChamber(?: Extension| Server| Git)?$'

function Get-OpenChamberProcesses {
    return @(Get-Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessName -match $processPattern })
}

function Write-Continuation {
    param([string]$Message)
    Write-Output $Message
    if ($ContinuationLog) {
        $parent = Split-Path -Parent $ContinuationLog
        if (-not (Test-Path -LiteralPath $parent)) { New-Item -ItemType Directory -Path $parent -Force | Out-Null }
        Add-Content -LiteralPath $ContinuationLog -Value $Message -Encoding UTF8
    }
}

function Repair-DesktopProjectStore {
    $databasePath = Join-Path $env:APPDATA 'OpenChamber\Local Storage\leveldb'
    $settingsPath = Join-Path $env:USERPROFILE '.config\openchamber\settings.json'
    $helper = Join-Path $PSScriptRoot 'repair-openchamber-project-store.cjs'
    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not (Test-Path -LiteralPath $databasePath -PathType Container)) { throw 'desktop project store is missing' }
    if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) { throw 'settings file is missing' }
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) { throw 'desktop project store helper is missing' }
    if (-not $node -or -not $npm) { throw 'node.exe and npm.cmd are required for desktop project store repair' }

    $toolDirectory = Join-Path $env:TEMP 'openchamber-ru-fix-leveldb'
    $moduleDirectory = Join-Path $toolDirectory 'node_modules\classic-level'
    if (-not (Test-Path -LiteralPath (Join-Path $moduleDirectory 'index.js') -PathType Leaf)) {
        New-Item -ItemType Directory -Path $toolDirectory -Force | Out-Null
        $installOutput = @(& $npm.Source install --prefix $toolDirectory --no-save --no-package-lock --no-fund --no-audit 'classic-level@3.0.0' 2>&1)
        if ($LASTEXITCODE -ne 0) { foreach ($line in $installOutput) { Write-Continuation ([string]$line) }; throw 'classic-level installation failed' }
    }

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
    $backupPath = "$databasePath.bak-$stamp"
    Copy-Item -LiteralPath $databasePath -Destination $backupPath -Recurse
    Write-Continuation "DESKTOP_PROJECT_STORE_BACKUP_CREATED: $backupPath"
    $previousNodePath = $env:NODE_PATH
    $env:NODE_PATH = Join-Path $toolDirectory 'node_modules'
    $output = @(& $node.Source $helper $databasePath $settingsPath 2>&1)
    $code = $LASTEXITCODE
    $env:NODE_PATH = $previousNodePath
    foreach ($line in $output) { Write-Continuation ([string]$line) }
    if ($code -ne 0 -or -not ($output -match 'DESKTOP_PROJECT_STORE_(OK|REPAIRED)')) { throw 'desktop project store repair failed' }
}

if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    Write-Output "OPENCHAMBER_RESTART_ERROR: executable not found: $exe"
    exit 1
}

$processes = @(Get-OpenChamberProcesses)
Write-Continuation "OPENCHAMBER_RESTART: processes=$(@($processes).Count)"

foreach ($process in $processes) {
    try {
        if ($process.MainWindowHandle -ne 0) {
            [void]$process.CloseMainWindow()
        }
    } catch {
        Write-Output "OPENCHAMBER_RESTART: graceful close skipped for pid=$($process.Id)"
    }
}

$deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(0, $GraceSeconds))
do {
    Start-Sleep -Milliseconds 250
    $remaining = @(Get-OpenChamberProcesses)
} while (@($remaining).Count -gt 0 -and [DateTime]::UtcNow -lt $deadline)

if (@($remaining).Count -gt 0) {
    if ($NoForce) {
        Write-Output 'OPENCHAMBER_RESTART_ERROR: processes still running after graceful close'
        exit 2
    }
    foreach ($process in $remaining) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    Start-Sleep -Seconds 1
    if (@(Get-OpenChamberProcesses).Count -gt 0) {
        Write-Output 'OPENCHAMBER_RESTART_ERROR: could not close all OpenChamber processes'
        exit 3
    }
}

if ($RepairDesktopProjectStore) {
    try { Repair-DesktopProjectStore }
    catch {
        Write-Continuation ("OPENCHAMBER_RESTART_ERROR: desktop project store repair failed: {0}" -f $_.Exception.Message)
        exit 4
    }
}

Start-Sleep -Seconds ([Math]::Max(0, $StartDelaySeconds))
Start-Process -FilePath $exe -WorkingDirectory (Split-Path -Parent $exe) | Out-Null
Start-Sleep -Seconds 2

if (@(Get-OpenChamberProcesses).Count -eq 0) {
    Write-Output 'OPENCHAMBER_RESTART_ERROR: application did not start'
    exit 4
}

Write-Output 'OPENCHAMBER_RESTART_OK'
if ($AfterScript) {
    if (-not (Test-Path -LiteralPath $AfterScript -PathType Leaf)) { Write-Continuation "OPENCHAMBER_RESTART_ERROR: continuation script not found: $AfterScript"; exit 5 }
    $continuationArgs = @('-NoProfile','-ExecutionPolicy','Bypass','-File',$AfterScript) + @($AfterArguments)
    Start-Process -FilePath 'powershell.exe' -ArgumentList $continuationArgs -WindowStyle Normal | Out-Null
    Write-Continuation 'OPENCHAMBER_RESTART: continuation started'
}
exit 0
