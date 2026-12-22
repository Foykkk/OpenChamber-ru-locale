<#
.SYNOPSIS
Закрывает и заново открывает установленный OpenChamber.

.DESCRIPTION
Штатно завершает окно и локальный фоновый сервер OpenChamber. Опционально
восстанавливает список проектов после остановки, затем запускает приложение.
#>
[CmdletBinding()]
param(
    [ValidateRange(1, 120)]
    [int]$GraceSeconds = 20,
    [ValidateRange(1, 120)]
    [int]$StartupSeconds = 40,
    [string]$ContinuationLog = '',
    [switch]$RepairDesktopProjectStore,
    [switch]$NoForce
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$install = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron'
$exe = Join-Path $install 'OpenChamber.exe'
$serviceExe = Join-Path $install 'OpenChamber Server.exe'
$profileDir = Join-Path $env:APPDATA 'OpenChamber'
$controlScript = Join-Path $PSScriptRoot 'openchamber-server-control.mjs'
$sessionId = (Get-Process -Id $PID).SessionId
$clock = [Diagnostics.Stopwatch]::StartNew()

function Get-OpenChamberComponents {
    Get-CimInstance Win32_Process -Filter "SessionId=$sessionId AND (Name LIKE 'OpenChamber%' OR Name LIKE 'opencode%')" |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith("$install\", [StringComparison]::OrdinalIgnoreCase) }
}

function Get-Desktop {
    param($Components)
    $Components | Where-Object { $_.ExecutablePath -eq $exe -and $_.CommandLine -and $_.CommandLine -notmatch '\s--type(?:=|\s)' }
}

function Write-Continuation {
    param([string]$Message)
    $Message = "{0:O} elapsedMs={1} {2}" -f [DateTimeOffset]::Now, $clock.ElapsedMilliseconds, $Message
    Write-Output $Message
    if ($ContinuationLog) {
        $parent = Split-Path -Parent $ContinuationLog
        if (-not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force | Out-Null
        }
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

function Invoke-ServiceControl {
    param([string]$NodeExe, [int]$ServiceId, [string]$Method)
    # Native stderr is captured without allowing PowerShell 5.1 to interrupt recovery.
    $ErrorActionPreference = 'Continue'
    $output = @(& $NodeExe $controlScript $profileDir $ServiceId $Method 2>&1)
    if ($LASTEXITCODE -ne 0) { throw ($output -join "`n") }
    Write-Continuation ($output -join "`n")
}

function Wait-ForExit {
    param([Diagnostics.Process[]]$Processes, [string]$Stage)
    $deadline = $clock.ElapsedMilliseconds + $GraceSeconds * 1000
    foreach ($process in $Processes) {
        $left = [Math]::Max(0, $deadline - $clock.ElapsedMilliseconds)
        if (-not $process.WaitForExit([int]$left)) {
            throw "$Stage timed out; pid=$($process.Id)"
        }
    }
}

if ($sessionId -eq 0 -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) {
    Write-Continuation 'OPENCHAMBER_RESTART_ERROR: desktop session or executable unavailable'
    exit 1
}

$closing = $false
$app = $null
try {
    $components = @(Get-OpenChamberComponents)
    $desktop = @(Get-Desktop $components)
    $servers = @($components | Where-Object ExecutablePath -eq $serviceExe)
    if ($desktop.Count -gt 1 -or $servers.Count -gt 1) {
        throw 'multiple OpenChamber instances in this session; cannot select one profile'
    }
    $node = Get-Command node.exe -CommandType Application | Select-Object -First 1
    if (-not (Test-Path -LiteralPath $controlScript -PathType Leaf)) { throw 'service control helper is missing' }
    if ($servers.Count) {
        Invoke-ServiceControl $node.Source $servers[0].ProcessId 'getServiceStatus'
    }

    $components | ForEach-Object { Write-Continuation "OPENCHAMBER_OLD_COMPONENT: pid=$($_.ProcessId) name=$($_.Name)" }
    # Keep process handles so a reused PID is never mistaken for the old process.
    $old = @($components | ForEach-Object {
        $process = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
        if ($process) {
            try { $null = $process.Handle; $process } catch { if (-not $process.HasExited) { throw } }
        }
    })
    $closing = $true
    if ($desktop.Count) {
        $gui = $old | Where-Object Id -eq $desktop[0].ProcessId
        if ($gui -and -not $gui.HasExited) {
            if ($gui.MainWindowHandle -eq 0) {
                # The single-instance app reveals its existing window on activation.
                Start-Process -FilePath $exe -WorkingDirectory $install
                $deadline = $clock.ElapsedMilliseconds + $GraceSeconds * 1000
                do {
                    Start-Sleep -Milliseconds 100
                    $gui.Refresh()
                } while (-not $gui.HasExited -and $gui.MainWindowHandle -eq 0 -and $clock.ElapsedMilliseconds -lt $deadline)
            }
            if (-not $gui.HasExited -and -not $gui.CloseMainWindow()) {
                throw "could not request desktop close; pid=$($gui.Id)"
            }
            Wait-ForExit -Processes @($gui) -Stage 'desktop shutdown'
            Write-Continuation "OPENCHAMBER_DESKTOP_STOPPED: pid=$($gui.Id)"
        }
    }

    if ($servers.Count) {
        $server = $old | Where-Object Id -eq $servers[0].ProcessId
        if ($server -and -not $server.HasExited) {
            Invoke-ServiceControl $node.Source $server.Id 'shutdown'
            Wait-ForExit -Processes @($server) -Stage 'service shutdown'
        }
        Write-Continuation "OPENCHAMBER_SERVICE_STOPPED: pid=$($servers[0].ProcessId)"
    }
    # Crashpad can outlive Electron and does not own application state or the server.
    $crashpadIds = @($components | Where-Object CommandLine -Match '\s--type=crashpad-handler(?:\s|$)' | ForEach-Object ProcessId)
    Wait-ForExit -Processes @($old | Where-Object Id -NotIn $crashpadIds) -Stage 'component shutdown'
    $remaining = @(Get-OpenChamberComponents | Where-Object CommandLine -NotMatch '\s--type=crashpad-handler(?:\s|$)')
    if ($remaining.Count) { throw "components appeared during shutdown; pids=$($remaining.ProcessId -join ',')" }
    foreach ($crashpad in @($old | Where-Object { $_.Id -in $crashpadIds -and -not $_.HasExited })) {
        Write-Continuation "OPENCHAMBER_CRASHPAD_RETAINED: pid=$($crashpad.Id)"
    }
    Write-Continuation 'OPENCHAMBER_COMPONENTS_STOPPED'

    if ($RepairDesktopProjectStore) {
        Repair-DesktopProjectStore
    }

    $app = Start-Process -FilePath $exe -WorkingDirectory $install -PassThru
    Write-Continuation "OPENCHAMBER_START_REQUESTED: pid=$($app.Id)"
    $deadline = $clock.ElapsedMilliseconds + $StartupSeconds * 1000
    do {
        $app.Refresh()
        if ($app.HasExited) { throw "new desktop exited with code $($app.ExitCode)" }
        $fresh = @(Get-OpenChamberComponents | Where-Object ExecutablePath -eq $serviceExe)
        if ($app.MainWindowHandle -ne 0 -and (-not $servers.Count -or $fresh.Count -eq 1)) {
            if ($servers.Count) {
                $ErrorActionPreference = 'Continue'
                $status = @(& $node.Source $controlScript $profileDir $fresh[0].ProcessId getServiceStatus --ready 2>&1)
                $code = $LASTEXITCODE
                $ErrorActionPreference = 'Stop'
                if ($code -eq 2) {
                    Start-Sleep -Milliseconds 150
                    continue
                }
                if ($code -ne 0) { throw ($status -join "`n") }
                Write-Continuation ($status -join "`n")
            }
            $serviceId = if ($fresh.Count -eq 1) { $fresh[0].ProcessId } else { 'none' }
            Write-Continuation "OPENCHAMBER_RESTART_OK: pid=$($app.Id) serverPid=$serviceId"
            exit 0
        }
        Start-Sleep -Milliseconds 150
    } while ($clock.ElapsedMilliseconds -lt $deadline)
    throw 'new desktop or its server did not start before the deadline'
} catch {
    Write-Continuation "OPENCHAMBER_RESTART_ERROR: $($_.Exception.Message)"
    if ($closing -and -not $app -and -not @(Get-Desktop @(Get-OpenChamberComponents)).Count) {
        $recovered = Start-Process -FilePath $exe -WorkingDirectory $install -PassThru
        Write-Continuation "OPENCHAMBER_RECOVERY_START_REQUESTED: pid=$($recovered.Id)"
    }
    exit 1
}
