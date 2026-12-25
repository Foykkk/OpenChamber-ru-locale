<#
.SYNOPSIS
Закрывает и заново открывает установленный OpenChamber (desktop + сервисы).

.DESCRIPTION
По умолчанию не изменяет настройки, проекты, чаты, базы или файлы установки.
С -RepairDesktopProjectStore перед запуском восстанавливает desktop project
store из локального settings.json после полного закрытия приложения.
Полная перезагрузка останавливает также вспомогательные сервисы
(OpenChamber Server / Git / Files): если старый сервис переживает рестарт,
новый desktop прикрепляется к нему и показывает устаревшие данные
(например, пустой список проектов).
С -NoForce выполняется только вежливое закрытие desktop: без force-убийства
и без остановки сервисов (осторожный ручной режим).
#>
# =============================================================================
# restart-openchamber.ps1 - controlled close/relaunch of the installed app
#
# RESPONSIBILITY: stop the OpenChamber desktop family (and optionally the
#   Server/Git/Files services), optionally rebuild the desktop project store
#   from settings.json while everything is closed, then relaunch and verify.
#   MUST NOT edit settings/preferences/chat data; the only write path is the
#   leveldb projects key via the repair helper (behind a backup).
# CALLED BY:      ru-fix.ps1 Start-RestartWorker (worker template runs it with
#   -RepairDesktopProjectStore inside the restart mutex) and manually.
# ENTRY POINTS:   -GraceSeconds (wait budget for graceful close), -StartDelaySeconds,
#   -ContinuationLog (append every marker to the worker's automatic-restart.log),
#   -RepairDesktopProjectStore (prepare tools + rebuild store), -NoForce (graceful
#   only; used for the cautious manual mode).
# KEY OUTPUT:     OPENCHAMBER_RESTART: desktopPids/servicePids/family stopped;
#   PREPARE_TOOLS_OK; DESKTOP_PROJECT_STORE_BACKUP_CREATED / _REPAIRED / _OK;
#   OPENCHAMBER_RESTART_OK: pid=... ; errors OPENCHAMBER_RESTART_ERROR: <why>.
#   Exit codes: 0 ok; 1 executable missing; 2 still running after graceful
#   close (-NoForce); 4 store repair failed OR app did not start; 5 repair-tools
#   preparation failed (app still alive - safe point to fix npm/network first).
# STATE:          reads %LOCALAPPDATA%\Programs\@openchamberelectron (exe,
#   services), %APPDATA%\OpenChamber\Local Storage\leveldb (+ .bak-* copies it
#   creates), settings.json (read-only); writes the continuation log.
# INVARIANTS:     tools preparation MUST stay before the stop steps (a failure
#   there leaves the app alive; the same failure inside step 3 would not);
#   desktop detection excludes Chromium helper processes (--type=) but family
#   stop covers all processes of the main exe; services must die together with
#   the desktop or the new instance attaches to stale data.
# MAINTENANCE:    see locale/notes/script-annotations.md - marker strings are
#   parsed by ru-fix.ps1/the worker template; keep them byte-identical.
# =============================================================================
[CmdletBinding()]
param(
    [int]$GraceSeconds = 10,
    [int]$StartDelaySeconds = 2,
    [string]$ContinuationLog = '',
    [switch]$RepairDesktopProjectStore,
    [switch]$NoForce
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$exe = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\OpenChamber.exe'
$installDir = Split-Path -Parent $exe
$sessionId = (Get-Process -Id $PID).SessionId

function Get-OpenChamberDesktop {
    # Chromium helpers have the same executable name but are not desktop instances.
    Get-CimInstance Win32_Process -Filter "Name='OpenChamber.exe' AND SessionId=$sessionId" |
        Where-Object { $_.ExecutablePath -eq $exe -and $_.CommandLine -and $_.CommandLine -notmatch '\s--type(?:=|\s)' } |
        ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
}

function Get-OpenChamberMainFamily {
    # Every process of the main executable (desktop instance plus its helpers).
    Get-CimInstance Win32_Process -Filter "Name='OpenChamber.exe' AND SessionId=$sessionId" |
        Where-Object { $_.ExecutablePath -eq $exe } |
        ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue }
}

function Get-OpenChamberServices {
    # Auxiliary long-lived services. If one of them survives a restart, the
    # freshly launched desktop attaches to the stale instance and shows stale
    # data (empty project list, "Cannot replace unreadable settings.json").
    Get-Process -Name 'OpenChamber Server', 'OpenChamber Git', 'OpenChamber Files' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -and $_.Path.StartsWith($installDir, [System.StringComparison]::OrdinalIgnoreCase) }
}

function Write-Continuation {
    # Single funnel for everything that must survive into the worker's
    # automatic-restart.log: stdout plus (optionally) the log file. The worker
    # template captures stdout of this script; the log keeps the record when
    # the window is closed or killed.
    param([string]$Message)
    Write-Output $Message
    if ($ContinuationLog) {
        $parent = Split-Path -Parent $ContinuationLog
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
        Add-Content -LiteralPath $ContinuationLog -Value $Message -Encoding UTF8
    }
}

function Prepare-RepairTools {
    # Prepare the classic-level module BEFORE the application is closed: step 3
    # then only reads an already-installed module, so an npm policy change or a
    # network failure can no longer leave OpenChamber shut down without being
    # able to start it again.
    $toolDirectory = Join-Path $env:TEMP 'openchamber-ru-fix-leveldb'
    $moduleDirectory = Join-Path $toolDirectory 'node_modules\classic-level'
    if (Test-Path -LiteralPath (Join-Path $moduleDirectory 'index.js') -PathType Leaf) {
        Write-Continuation 'PREPARE_TOOLS_OK: classic-level уже установлен'
        return
    }
    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $node -or -not $npm) {
        throw 'node.exe and npm.cmd are required for desktop project store repair'
    }
    New-Item -ItemType Directory -Path $toolDirectory -Force | Out-Null
    # npm can write policy warnings (npm 11 allowScripts) to stderr; under
    # $ErrorActionPreference = 'Stop' a 2>&1 redirect turns them into
    # terminating errors, so collect the output under Continue and decide by
    # exit code alone.
    $previousEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $installOutput = @(& $npm.Source install --prefix $toolDirectory --no-save --no-package-lock --no-fund --no-audit 'classic-level@3.0.0' 2>&1)
        $installCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousEap
    }
    foreach ($line in @($installOutput)) { Write-Continuation ([string]$line) }
    if ($installCode -ne 0) { throw 'classic-level installation failed' }
    Write-Continuation 'PREPARE_TOOLS_OK: classic-level установлен'
}

function Repair-DesktopProjectStore {
    # Rebuild the desktop project list inside leveldb from settings.json.
    # Requires: the app family already stopped (the store is lock-free only
    # then), the helper's classic-level module prepared by Prepare-RepairTools,
    # and a fresh .bak copy taken here before any write. Success is decided by
    # the helper's exit code AND its OK/REPAIRED marker - never by exceptions
    # alone (PS-030: stderr output must not abort the run under Stop).
    $databasePath = Join-Path $env:APPDATA 'OpenChamber\Local Storage\leveldb'
    $settingsPath = Join-Path $env:USERPROFILE '.config\openchamber\settings.json'
    $helper = Join-Path $PSScriptRoot 'repair-openchamber-project-store.cjs'
    if (-not (Test-Path -LiteralPath $databasePath -PathType Container)) {
        throw 'desktop project store is missing'
    }
    if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
        throw 'settings file is missing'
    }
    if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) {
        throw 'desktop project store helper is missing'
    }
    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if (-not $node -or -not $npm) {
        throw 'node.exe and npm.exe are required for desktop project store repair'
    }

    $toolDirectory = Join-Path $env:TEMP 'openchamber-ru-fix-leveldb'
    $moduleDirectory = Join-Path $toolDirectory 'node_modules\classic-level'
    if (-not (Test-Path -LiteralPath (Join-Path $moduleDirectory 'index.js') -PathType Leaf)) {
        # Preparation now runs before the application is closed
        # (Prepare-RepairTools); a missing module here means that step never
        # ran or was skipped.
        throw 'classic-level module is missing: prepare tools before closing the app'
    }

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmssfff'
    $backupPath = "$databasePath.bak-$stamp"
    Copy-Item -LiteralPath $databasePath -Destination $backupPath -Recurse
    Write-Continuation "DESKTOP_PROJECT_STORE_BACKUP_CREATED: $backupPath"

    $previousNodePath = $env:NODE_PATH
    $previousEap = $ErrorActionPreference
    $env:NODE_PATH = Join-Path $toolDirectory 'node_modules'
    # Same reasoning as the npm install above: the helper may write diagnostics to
    # stderr, and under 'Stop' a 2>&1 redirect would abort the repair.
    $ErrorActionPreference = 'Continue'
    try {
        $output = @(& $node.Source $helper $databasePath $settingsPath 2>&1)
        $code = $LASTEXITCODE
    } finally {
        $env:NODE_PATH = $previousNodePath
        $ErrorActionPreference = $previousEap
    }
    foreach ($line in @($output)) {
        Write-Continuation ([string]$line)
    }
    if ($code -ne 0 -or -not ($output -match 'DESKTOP_PROJECT_STORE_(OK|REPAIRED)')) {
        throw 'desktop project store repair failed'
    }
}

if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    Write-Continuation "OPENCHAMBER_RESTART_ERROR: executable not found: $exe"
    exit 1
}

# Prepare the repair toolchain while the application is still running: a
# preparation failure here is harmless (nothing has been stopped yet), while
# the same failure inside step 3 would leave OpenChamber shut down.
if ($RepairDesktopProjectStore) {
    Write-Output 'Подготовка инструмента ремонта store (до закрытия приложения) …'
    try {
        Prepare-RepairTools
    } catch {
        Write-Continuation ("OPENCHAMBER_RESTART_ERROR: repair tools preparation failed: {0}" -f $_.Exception.Message)
        exit 5
    }
}

# Step 1: stop the desktop instance, then the auxiliary services.
Write-Output 'Шаг 1/5: закрываю OpenChamber (desktop) …'
$processes = @(Get-OpenChamberDesktop)
Write-Continuation "OPENCHAMBER_RESTART: desktopPids=$(($processes | ForEach-Object Id) -join ',')"

foreach ($process in $processes) {
    try {
        if ($process.MainWindowHandle -ne 0) {
            [void]$process.CloseMainWindow()
        }
    } catch {
        Write-Continuation "OPENCHAMBER_RESTART: graceful close skipped for pid=$($process.Id)"
    }
}

$deadline = [DateTime]::UtcNow.AddSeconds([Math]::Max(0, $GraceSeconds))
do {
    Start-Sleep -Milliseconds 250
    $remaining = @(Get-OpenChamberDesktop)
} while ($remaining.Count -gt 0 -and [DateTime]::UtcNow -lt $deadline)

if (@($remaining).Count -gt 0) {
    if ($NoForce) {
        Write-Continuation 'OPENCHAMBER_RESTART_ERROR: processes still running after graceful close'
        exit 2
    }
    Write-Output 'Шаг 1/5: принудительно останавливаю оставшиеся desktop-процессы …'
    foreach ($process in @(Get-OpenChamberMainFamily)) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
}

if (-not $NoForce) {
    Write-Output 'Шаг 1/5: останавливаю сервисы (Server/Git/Files) …'
    $services = @(Get-OpenChamberServices)
    Write-Continuation "OPENCHAMBER_RESTART: servicePids=$(($services | ForEach-Object Id) -join ',')"
    foreach ($service in $services) {
        Stop-Process -Id $service.Id -Force -ErrorAction SilentlyContinue
    }
}

# Step 2: verify that nothing of the family is left (a restarted service may
# respawn during the close; retry the stop before giving up).
Write-Output 'Шаг 2/5: проверяю, что все процессы остановлены …'
for ($attempt = 0; $attempt -lt 3; $attempt++) {
    Start-Sleep -Seconds 2
    $leftDesktop = @(Get-OpenChamberMainFamily)
    $leftServices = @(Get-OpenChamberServices)
    if (($leftDesktop.Count + $leftServices.Count) -eq 0) { break }
    if ($NoForce) { break }
    foreach ($process in $leftDesktop) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    foreach ($service in $leftServices) {
        Stop-Process -Id $service.Id -Force -ErrorAction SilentlyContinue
    }
}
if (@($leftDesktop).Count + @($leftServices).Count -gt 0) {
    Write-Continuation "OPENCHAMBER_RESTART_ERROR: could not close all OpenChamber processes: desktop=$(($leftDesktop | ForEach-Object Id) -join ','), services=$(($leftServices | ForEach-Object Id) -join ',')"
    exit 3
}
Write-Continuation 'OPENCHAMBER_RESTART: family stopped, 0 remaining'

# Step 3: repair the desktop project store before the app re-reads it.
if ($RepairDesktopProjectStore) {
    Write-Output 'Шаг 3/5: восстанавливаю store проектов из settings.json …'
    try {
        Repair-DesktopProjectStore
    } catch {
        Write-Continuation ("OPENCHAMBER_RESTART_ERROR: desktop project store repair failed: {0}" -f $_.Exception.Message)
        exit 4
    }
}

# Step 4: launch.
Write-Output 'Шаг 4/5: запускаю OpenChamber …'
Start-Sleep -Seconds ([Math]::Max(0, $StartDelaySeconds))
$app = Start-Process -FilePath $exe -WorkingDirectory (Split-Path -Parent $exe) -PassThru
Start-Sleep -Seconds 2

# Step 5: verify.
Write-Output 'Шаг 5/5: проверяю запуск …'
if ($app.HasExited) {
    Write-Continuation 'OPENCHAMBER_RESTART_ERROR: application did not start'
    exit 4
}

Write-Continuation "OPENCHAMBER_RESTART_OK: pid=$($app.Id)"
Write-Output "Готово: OpenChamber запущен (pid $($app.Id))."
exit 0
