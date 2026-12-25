<#
.SYNOPSIS
Запускает патчер русской локали OpenChamber на любой машине.

.DESCRIPTION
Находит Python, передаёт режим в patch-russian-locale.py и возвращает его код
выхода. Для check/status можно запросить машинный JSON (-Json), чтобы обвязка
не разбирала текст регулярками.

.PARAMETER Mode
check | offline | status | patch | heal

.PARAMETER Json
Для check/status добавить --json и вернуть JSON.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/run-russian-patch.ps1 -Mode status -Json
#>
# =============================================================================
# run-russian-patch.ps1 - thin launcher for patch-russian-locale.py
#
# RESPONSIBILITY: locate a Python 3 interpreter (local installs 3.14..3.11
#   first, then PATH python.exe, then the py launcher), map the -Mode value to
#   the patcher's CLI flags and forward the exit code unchanged. Owns nothing:
#   all patching logic lives in patch-russian-locale.py.
# CALLED BY:      ru-fix.ps1 (status/check/offline/patch steps via Invoke-PS)
#   and manually (the readme cheat sheet).
# ENTRY POINTS:   -Mode check|offline|status|patch|heal; -Json adds --json for
#   check/status so callers can parse machine output instead of regexing text.
# KEY OUTPUT:     whatever the patcher prints; exit code = patcher's code
#   (ru-fix.ps1 gates on it: e.g. status pendingTranslations drives the
#   translation-completeness gate).
# STATE:          none of its own; the patcher writes locale/data + state.
# INVARIANTS:     the Mode->flags mapping and the candidate list are the contract
#   with the patcher; keep both in sync when patch-russian-locale.py changes;
#   never swallow the exit code (ru-fix gates on it).
# MAINTENANCE:    see locale/notes/script-annotations.md.
# =============================================================================
param(
    [Parameter(Position = 0)]
    [ValidateSet('check', 'offline', 'status', 'patch', 'heal')]
    [string]$Mode = 'check',

    [switch]$Json
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $MyInvocation.MyCommand.Path
$patch = Join-Path $project 'patch-russian-locale.py'
if (-not (Test-Path -LiteralPath $patch)) {
    throw "patch script not found: $patch"
}

$arguments = @()
switch ($Mode) {
    'check'   { $arguments = @('--check') }
    'offline' { $arguments = @('--offline') }
    'status'  { $arguments = @('--status') }
    'patch'   { $arguments = @() }
    'heal'    { $arguments = @('--heal') }
}
if ($Json -and ($Mode -eq 'check' -or $Mode -eq 'status')) {
    $arguments += '--json'
}

$candidates = @(
    "$env:LOCALAPPDATA\Programs\Python\Python314\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe"
) | Where-Object { Test-Path -LiteralPath $_ }

$python = $candidates | Select-Object -First 1
if (-not $python) {
    $command = Get-Command python.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { $python = $command.Source }
}
if ($python) {
    & $python $patch @arguments
    exit $LASTEXITCODE
}

$launcher = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
if ($launcher) {
    & $launcher.Source -3 $patch @arguments
    exit $LASTEXITCODE
}

throw 'Python 3 not found (expected a local Python 3.11+ or py.exe)'
