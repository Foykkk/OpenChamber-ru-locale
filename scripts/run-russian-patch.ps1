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
