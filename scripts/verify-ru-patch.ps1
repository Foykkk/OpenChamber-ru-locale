<#
.SYNOPSIS
Проверяет, что пропатченный OpenChamber синтаксически цел.

.DESCRIPTION
Извлекает dist-bundle/main.mjs и dist-bundle/early-startup.mjs из app.asar
во временную папку, запускает node --check, затем проверяет пропатченные
web-бандлы и ru-openchamber*.js. Временная папка удаляется всегда.
Ничего в установке не меняет.

Exit code: 0 = OK, 1 = ошибка или битый синтаксис.

.PARAMETER Json
Вернуть машинный JSON.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/verify-ru-patch.ps1
#>
# =============================================================================
# verify-ru-patch.ps1 - syntactic proof that the patched install is intact
#
# RESPONSIBILITY: extract the patched server bundles from app.asar into a temp
#   folder, run `node --check` on them plus the ru dictionaries and the patched
#   web bundles (list from ru-patch-state.json, or newest katex/index/
#   penDragRelay bundles as fallback). READ-ONLY toward the installation: the
#   temp folder is always removed; nothing in %LOCALAPPDATA% is modified.
# CALLED BY:      ru-fix.ps1 (verify steps in auto/apply/publish) and
#   manually after patching.
# ENTRY POINTS:   -Json -> machine-readable { ok, errors, checked }.
# KEY OUTPUT:     VERIFY_OK / VERIFY_FAILED; exit 0 when every checked file
#   passes node --check, 1 on any failure (extract, syntax, missing asset).
# STATE:          reads app.asar, web-dist assets, locale/state/
#   ru-patch-state.json; writes only locale/state/tmp-verify-* (removed in the
#   finally block).
# INVARIANTS:     every native call (npx asar extract, node --check) runs under
#   local Continue + $LASTEXITCODE decision (PS-030: stderr under Stop kills
#   the script); temp cleanup happens even on failure.
# MAINTENANCE:    see locale/notes/script-annotations.md.
# =============================================================================
[CmdletBinding()]
param(
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-RepoRoot {
    # Walk up from this script until a .git is found; works in the internal
    # Projects layout (three levels up) and the flat public clone (one level).
    $dir = $PSScriptRoot
    while ($dir) {
        if (Test-Path -LiteralPath (Join-Path $dir '.git')) {
            $previous = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $out = @(& git -C $dir rev-parse --show-toplevel 2>&1 | ForEach-Object { "$_" })
            $code = $LASTEXITCODE
            $ErrorActionPreference = $previous
            if ($code -eq 0 -and $out.Count -gt 0) {
                return ($out -join "`n").Trim()
            }
        }
        $dir = Split-Path -Parent $dir
    }
    throw "not a git repository (walked up from $PSScriptRoot)"
}

function Get-NodeExe {
    $node = 'C:\Program Files\nodejs\node.exe'
    if (Test-Path -LiteralPath $node) { return $node }
    $command = Get-Command node.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    throw 'node.exe not found (expected C:\Program Files\nodejs\node.exe or PATH)'
}

function Invoke-NodeCheck {
    param([string]$Node, [string]$File)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $out = @(& $Node --check $File 2>&1 | ForEach-Object { "$_" })
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    return [pscustomobject]@{
        Code   = [int]$code
        Output = ($out -join "`n").Trim()
    }
}

function Write-Result {
    param([bool]$Ok, [string[]]$Errors, [string[]]$Checked)
    if ($Json) {
        [ordered]@{ ok = $Ok; errors = $Errors; checked = $Checked } |
            ConvertTo-Json -Depth 5
        return
    }
    foreach ($item in $Checked) { Write-Output "OK: $item" }
    foreach ($err in $Errors) { Write-Output "ERROR: $err" }
    if ($Ok) { Write-Output 'VERIFY_OK' } else { Write-Output 'VERIFY_FAILED' }
}

try {
    $repo = Get-RepoRoot
    # Flat public clone: the repository root is the locale root itself; internal
    # Projects layout: locale sits under <repo>\OpenChamber\locale.
    $localeDir = Join-Path $repo 'OpenChamber\locale'
    if (-not (Test-Path -LiteralPath $localeDir)) { $localeDir = Split-Path -Parent $PSScriptRoot }
    $node = Get-NodeExe
    $asar = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\resources\app.asar'
    $assets = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\resources\web-dist\assets'
    if (-not (Test-Path -LiteralPath $asar)) { throw "app.asar not found: $asar" }
    if (-not (Test-Path -LiteralPath $assets)) { throw "web-dist assets not found: $assets" }

    $tmp = Join-Path $localeDir ("state\tmp-verify-" + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    $errors = @()
    $checked = @()

    Push-Location $tmp
    try {
        foreach ($name in @('dist-bundle/main.mjs', 'dist-bundle/early-startup.mjs')) {
            $base = Split-Path -Leaf $name
            $outFile = Join-Path $tmp $base
            Remove-Item -LiteralPath $outFile -Force -ErrorAction SilentlyContinue
            $previous = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            $extractOut = @(& npx --yes @electron/asar extract-file $asar $name 2>&1 | ForEach-Object { "$_" })
            $extractCode = $LASTEXITCODE
            $ErrorActionPreference = $previous
            if ($extractCode -ne 0 -or -not (Test-Path -LiteralPath $outFile)) {
                $message = ($extractOut | Select-Object -Last 3) -join ' '
                $errors += "extract failed: $name ($message)"
                continue
            }
            $result = Invoke-NodeCheck -Node $node -File $outFile
            if ($result.Code -ne 0) {
                $errors += "node --check failed: $name :: $($result.Output)"
            } else {
                $checked += "asar:$name"
            }
        }
    } finally {
        Pop-Location
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }

    foreach ($name in @('ru-openchamber.js', 'ru-openchamber-copy.js')) {
        $file = Join-Path $assets $name
        if (Test-Path -LiteralPath $file) {
            $result = Invoke-NodeCheck -Node $node -File $file
            if ($result.Code -ne 0) {
                $errors += "node --check failed: $name :: $($result.Output)"
            } else {
                $checked += "asset:$name"
            }
        } else {
            $errors += "missing asset: $name"
        }
    }

    $stateBundles = @()
    $statePath = Join-Path $localeDir 'state\ru-patch-state.json'
    if (Test-Path -LiteralPath $statePath) {
        try {
            $state = [IO.File]::ReadAllText($statePath, [Text.Encoding]::UTF8) | ConvertFrom-Json
            $stateBundles = @($state.bundles.PSObject.Properties.Name)
        } catch {
            $stateBundles = @()
        }
    }

    $toCheck = @($stateBundles | Where-Object { $_ -and (Test-Path -LiteralPath (Join-Path $assets $_)) } | Select-Object -Unique)
    if ($toCheck.Count -eq 0) {
        $toCheck = @()
        foreach ($pattern in @('katex.min-*.js', 'index-*.js', 'penDragRelay-*.js')) {
            $file = Get-ChildItem -LiteralPath $assets -Filter $pattern -File -ErrorAction SilentlyContinue |
                Sort-Object LastWriteTime -Descending |
                Select-Object -First 1
            if ($file) { $toCheck += $file.Name }
        }
    }

    foreach ($name in $toCheck) {
        $file = Join-Path $assets $name
        if (-not (Test-Path -LiteralPath $file)) {
            $errors += "missing bundle: $name"
            continue
        }
        $result = Invoke-NodeCheck -Node $node -File $file
        if ($result.Code -ne 0) {
            $errors += "node --check failed: $name :: $($result.Output)"
        } else {
            $checked += "bundle:$name"
        }
    }

    $ok = ($errors.Count -eq 0)
    Write-Result -Ok $ok -Errors $errors -Checked $checked
    if (-not $ok) { exit 1 }
} catch {
    if ($Json) {
        [ordered]@{ ok = $false; errors = @($_.Exception.Message); checked = @() } |
            ConvertTo-Json -Depth 5
    } else {
        Write-Output "ERROR: $($_.Exception.Message)"
        Write-Output 'VERIFY_FAILED'
    }
    exit 1
}
