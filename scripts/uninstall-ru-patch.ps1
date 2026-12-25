<#
.SYNOPSIS
Откат RU-патча OpenChamber к стоковой установке (до патча русской локали).

.DESCRIPTION
Восстанавливает исходные файлы из бэкапов locale/backups/openchamber-web-dist
(последний .bak на каждое имя файла — это оригинал до патча текущей версии),
удаляет созданные патчером словари ru-openchamber*.js и помечает state-штамп
как снятый. Ничего не перезапускает: чтобы увидеть стоковый UI, нужен полный
перезапуск OpenChamber из трея.

Защита от устаревших бэкапов: если хэши файлов на диске не совпадают со
state-штампом (приложение обновлялось или патчилось заново), откат без -Force
запрещен — восстановление старых бэкапов поверх новой версии сломает установку.

.PARAMETER DryRun
Только показать план (что будет восстановлено/удалено), без изменений.

.PARAMETER Force
Провести откат даже при несовпадении хэшей со state (осознанный риск).

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/uninstall-ru-patch.ps1 -DryRun
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/uninstall-ru-patch.ps1

Exit code: 0 = OK (или план в DryRun), 1 = ошибка или откат запрещен.
#>
# =============================================================================
# uninstall-ru-patch.ps1 - roll the RU patch back to the stock installation
#
# RESPONSIBILITY: restore the newest per-file *.bak from
#   locale/backups/openchamber-web-dist over the patched targets (assets +
#   app.asar), delete the patcher dictionaries (ru-openchamber*.js) and mark
#   the state snapshot as uninstalled (rename, never delete). MUST NOT restart
#   the app (a full tray restart is needed to see stock UI), MUST NOT touch
#   settings/preferences/chat data.
# CALLED BY:      manually only (rollback path); no script calls it.
# ENTRY POINTS:   -DryRun -> print the plan only; -Force -> proceed even when
#   on-disk hashes disagree with the state stamp (deliberate risk).
# KEY OUTPUT:     RU_UNINSTALL: assets/backups, the plan block, per-file
#   restored/deleted lines, RU_UNINSTALL: OK at the end; errors RU_UNINSTALL_FAILED
#   (exit 1) or RU_UNINSTALL_BLOCKED (exit 4, stale backups vs current version -
#   run -Mode auto first, then uninstall).
# STATE:          reads web-dist assets + app.asar + ru-patch-state.json;
#   writes the restored files and renames the state file; backups are read-only.
# INVARIANTS:     stale guard: when disk hashes != state hashes the rollback is
#   refused without -Force, because old backups over a new version would brick
#   the install; restore targets are discovered by scanning backup names (bundle
#   names change between versions), never hardcoded; every restore is verified
#   by post-copy hash; a partial failure exits 1 with the manual-cleanup hint.
# MAINTENANCE:    see locale/notes/script-annotations.md.
# =============================================================================
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Force
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Fail {
    param([string]$Message)
    Write-Output "RU_UNINSTALL_FAILED: $Message"
    exit 1
}

function Get-Sha256 {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Get-LatestBackup {
    param([string]$Directory, [string]$Pattern)
    $candidates = @(Get-ChildItem -LiteralPath $Directory -Filter $Pattern -File -ErrorAction SilentlyContinue)
    if ($candidates.Count -eq 0) { return $null }
    # Именаcontainstamp yyyyMMdd-HHmmss — сортировка по имени = хронологическая.
    return ($candidates | Sort-Object Name -Descending | Select-Object -First 1).FullName
}

$assets = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\resources\web-dist\assets'
$asar = Join-Path (Split-Path $assets -Parent | Split-Path -Parent) 'app.asar'
$stateFile = Join-Path $PSScriptRoot '..\state\ru-patch-state.json'
$backupDir = Join-Path $PSScriptRoot '..\backups\openchamber-web-dist'

if (-not (Test-Path -LiteralPath $assets)) {
    Fail "установка OpenChamber не найдена: $assets"
}

Write-Output "RU_UNINSTALL: assets=$assets"
Write-Output "RU_UNINSTALL: backups=$backupDir"

# --- Состояние и проверка актуальности -------------------------------------
$state = $null
if (Test-Path -LiteralPath $stateFile) {
    try {
        $state = Get-Content -LiteralPath $stateFile -Raw -ErrorAction Stop | ConvertFrom-Json
    } catch {
        Write-Output 'RU_UNINSTALL: state-файл поврежден — читаю бэкапы напрямую'
    }
}

$restoreTargets = @()
if (Test-Path -LiteralPath $backupDir) {
    # Имя цели = имя .bak-файла без хвоста ".<stamp>.bak"; имена бандлов между
    # версиями меняются, поэтому сканируем все бэкапы, а не хардкодим список.
    $seen = @{}
    foreach ($file in @(Get-ChildItem -LiteralPath $backupDir -Filter '*.bak' -File -ErrorAction SilentlyContinue)) {
        $targetName = $file.Name -replace '\.\d{8}-\d{6}(-manual)?\.bak$', ''
        if (-not $targetName) { $targetName = $file.Name }
        # Словари патчера (ru-openchamber*) при откате удаляются, а не
        # восстанавливаются — бэкап словаря не нужен.
        if ($targetName -like 'ru-openchamber*') { continue }
        if ($seen.ContainsKey($targetName)) { continue }
        $seen[$targetName] = $true
        $targetPath = if ($targetName -eq 'app.asar') { $asar } else { Join-Path $assets $targetName }
        $restoreTargets += @{ Name = $targetName; Path = $targetPath }
    }
}

if (-not $restoreTargets) {
    Fail "бэкапов не найдено: $backupDir — откатывать нечего"
}

# Стale-защита: хэши на диске должны совпадать со state (файлы пропатчены именно
# в том состоянии, которое описывает state).
if ($state) {
    $mismatch = @()
    foreach ($prop in @('bundles', 'asar')) {
        $hashes = $state.$prop
        if ($prop -eq 'bundles') {
            foreach ($item in $hashes.PSObject.Properties) {
                $path = Join-Path $assets $item.Name
                if (-not (Test-Path -LiteralPath $path)) { $mismatch += "$($item.Name): файл отсутствует"; continue }
                if ((Get-Sha256 -Path $path) -ne $item.Value) { $mismatch += "$($item.Name): хэш не совпадает со state" }
            }
        } else {
            if ($state.asar -and (Test-Path -LiteralPath $asar)) {
                if ((Get-Sha256 -Path $asar) -ne $state.asar) { $mismatch += "app.asar: хэш не совпадает со state" }
            }
        }
    }
    if ($mismatch.Count -gt 0) {
        Write-Output 'RU_UNINSTALL: файлы на диске отличаются от state-штампа (приложение обновлялось или патчилось заново):'
        foreach ($line in $mismatch) { Write-Output "  $line" }
        if (-not $Force) {
            Write-Output 'RU_UNINSTALL_BLOCKED: откат запрещен — старые бэкапы могут не соответствовать текущей версии.'
            Write-Output 'Сначала запустите -Mode auto (актуальный патч), потом uninstall; либо -Force на свой риск.'
            exit 4
        }
        Write-Output 'RU_UNINSTALL: -Force — продолжаю откат даже при несовпадении хэшей'
    }
} else {
    Write-Output 'RU_UNINSTALL: state-файл отсутствует — откатываюсь по последним .bak на каждое имя'
}

# --- Собираю план ----------------------------------------------------------
$plan = @()
foreach ($entry in $restoreTargets) {
    if (-not (Test-Path -LiteralPath $entry.Path)) { continue }
    $backup = $null
    if (Test-Path -LiteralPath $backupDir) {
        $backup = Get-LatestBackup -Directory $backupDir -Pattern "$($entry.Name).*.bak"
    }
    $plan += @{ Action = 'restore'; Name = $entry.Name; Target = $entry.Path; Backup = $backup }
}
$dictNames = @('ru-openchamber.js', 'ru-openchamber-copy.js')
if ($state -and $state.dictionaries) {
    $dictNames = @($state.dictionaries.PSObject.Properties.Name)
}
foreach ($name in $dictNames) {
    $path = Join-Path $assets $name
    if (Test-Path -LiteralPath $path) {
        $plan += @{ Action = 'delete'; Name = $name; Target = $path; Backup = $null }
    }
}

if ($plan.Count -eq 0) {
    Write-Output 'RU_UNINSTALL: нечего откатывать — файлы уже стоковые?'
    exit 0
}

Write-Output ''
Write-Output '== План =='
foreach ($item in $plan) {
    if ($item.Action -eq 'restore') {
        if ($item.Backup) { Write-Output "  restore: $($item.Name) <- $(Split-Path $item.Backup -Leaf)" }
        else { Write-Output "  restore: $($item.Name) — БЭКАП НЕ НАЙДЕН (пропускаю)" }
    } else {
        Write-Output "  delete: $($item.Name)"
    }
}

if ($DryRun) {
    Write-Output ''
    Write-Output 'RU_UNINSTALL: DryRun — ничего не менял'
    exit 0
}

# --- Откат ----------------------------------------------------------------
Write-Output ''
Write-Output '== Откат =='
$failures = @()
foreach ($item in $plan) {
    if ($item.Action -eq 'restore') {
        if (-not $item.Backup) {
            Write-Output "  Пропуск (нет бэкапа): $($item.Name)"
            $failures += "нет бэкапа для $($item.Name)"
            continue
        }
        try {
            Copy-Item -LiteralPath $item.Backup -Destination $item.Target -Force
            if ((Get-Sha256 -Path $item.Target) -ne (Get-Sha256 -Path $item.Backup)) {
                $failures += "хэш не сошёлся после восстановления: $($item.Name)"
                continue
            }
            Write-Output "  Восстановлено: $($item.Name)"
        } catch {
            $failures += "не удалось восстановить $($item.Name): $($_.Exception.Message)"
        }
    } else {
        try {
            Remove-Item -LiteralPath $item.Target -Force
            Write-Output "  Удалено: $($item.Name)"
        } catch {
            $failures += "не удалось удалить $($item.Name): $($_.Exception.Message)"
        }
    }
}

if (Test-Path -LiteralPath $stateFile) {
    try {
        $newName = Join-Path (Split-Path $stateFile -Parent) ("ru-patch-state.uninstalled-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + ".json")
        Move-Item -LiteralPath $stateFile -Destination $newName -Force
        Write-Output "  State помечен снятым: $(Split-Path $newName -Leaf)"
    } catch {
        $failures += "не удалось переименовать state: $($_.Exception.Message)"
    }
}

if ($failures.Count -gt 0) {
    Write-Output ''
    foreach ($line in $failures) { Write-Output "  ОШИБКА: $line" }
    Fail "откат выполнен не полностью — разберитесь вручную (бэкапы: $backupDir)"
}

Write-Output ''
Write-Output 'RU_UNINSTALL: OK — файлы восстановлены из бэкапов, словари удалены'
Write-Output 'Полностью перезапустите OpenChamber (закрыть из трея и открыть заново), чтобы увидеть стоковый интерфейс.'
Write-Output 'Чтобы вернуть русский UI, снова запустите -Mode auto.'
exit 0