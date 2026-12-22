<#
.SYNOPSIS
Safely stage and optionally publish changes to the public locale repository.

.DESCRIPTION
Only README.md, AI-PROMPT.md, LICENSE, .gitignore, data/, and scripts/ are
eligible for a public commit. The script rejects state, backup, exchange,
private-path, and secret content before committing. Push is opt-in.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\publish-public.ps1 -DryRun

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\publish-public.ps1 `
    -Message "fix: update Russian locale" -Push
#>
[CmdletBinding()]
param(
    [string]$Message = 'chore: update public locale',
    [switch]$Push,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$allowed = @(
    'README.md',
    'AI-PROMPT.md',
    'PUBLIC-UPDATE.md',
    'RESTART-OPENCHAMBER.md',
    'LICENSE',
    '.gitignore',
    'data',
    'scripts'
)
$forbidden = '(?i)(^|/)(state|backups?|exchange|notes)(/|$)|(^|/)\.git(/|$)'
$secret = '(?i)(ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|sk-[A-Za-z0-9]+|BEGIN [^-]+ PRIVATE KEY|id_ed25519|100\.99\.200\.4)'
$privatePath = '(?i)(C:\\Users\\(?!<user>|%USERPROFILE%|`?\$env:USERPROFILE)|/home/(?!<user>)[A-Za-z0-9._-]+/)'

function Invoke-Git {
    param([string[]]$Arguments)
    & git.exe -C $root @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "git failed with exit code ${LASTEXITCODE}: $($Arguments -join ' ')"
    }
}

function Get-ChangedPaths {
    $lines = @(& git.exe -C $root status --porcelain=v1 --untracked-files=all)
    if ($LASTEXITCODE -ne 0) { throw 'git status failed' }
    return @(
        foreach ($line in $lines) {
            if ($line.Length -lt 4) { continue }
            $path = $line.Substring(3).Trim()
            if ($path -match ' -> ') { $path = ($path -split ' -> ')[-1] }
            $path.Replace('\', '/')
        }
    )
}

function Test-AllowedPath {
    param([string]$Path)
    if ($Path -match $forbidden) { return $false }
    foreach ($prefix in $allowed) {
        if ($Path -eq $prefix -or $Path.StartsWith("$prefix/")) { return $true }
    }
    return $false
}

function Get-ScanText {
    param([string]$Path)
    $full = Join-Path $root ($Path.Replace('/', '\'))
    if (-not (Test-Path -LiteralPath $full -PathType Leaf)) { return '' }
    return [IO.File]::ReadAllText($full)
}

if ([string]::IsNullOrWhiteSpace($Message)) {
    throw 'Commit message must not be empty.'
}

$changed = @(Get-ChangedPaths)
$outside = @($changed | Where-Object { -not (Test-AllowedPath $_) })
if ($outside.Count -gt 0) {
    throw "Refusing paths outside the public allowlist: $($outside -join ', ')"
}

if ($DryRun) {
    if ($changed.Count -eq 0) {
        Write-Output 'PUBLIC_UPDATE: CLEAN'
    } else {
        Write-Output 'PUBLIC_UPDATE: DRY_RUN'
        $changed | ForEach-Object { Write-Output "  $_" }
    }
    exit 0
}

Invoke-Git @('add', '--', 'README.md', 'AI-PROMPT.md', 'PUBLIC-UPDATE.md', 'RESTART-OPENCHAMBER.md', 'LICENSE', '.gitignore', 'data', 'scripts')

$staged = @(& git.exe -C $root diff --cached --name-only)
if ($LASTEXITCODE -ne 0) { throw 'git diff --cached failed' }
$staged = @($staged | ForEach-Object { $_.Replace('\', '/') })
if ($staged.Count -eq 0) {
    Write-Output 'PUBLIC_UPDATE: NOTHING_TO_COMMIT'
    exit 0
}

$badStaged = @($staged | Where-Object { -not (Test-AllowedPath $_) })
if ($badStaged.Count -gt 0) {
    throw "Refusing staged paths outside the public allowlist: $($badStaged -join ', ')"
}

foreach ($path in $staged) {
    if ($path -eq 'scripts/publish-public.ps1') {
        continue
    }
    $text = Get-ScanText $path
    if ($text -match $secret) {
        throw "Secret-like content found in staged file: $path"
    }
    if ($text -match $privatePath) {
        throw "Private absolute path found in staged file: $path"
    }
}

Write-Output 'PUBLIC_UPDATE: SECRET_SCAN_OK'
Write-Output 'PUBLIC_UPDATE: FILES'
$staged | ForEach-Object { Write-Output "  $_" }

Invoke-Git @('commit', '-m', $Message)
if ($Push) {
    Invoke-Git @('push', 'origin', 'main')
    Write-Output 'PUBLIC_UPDATE: PUSHED'
} else {
    Write-Output 'PUBLIC_UPDATE: COMMITTED (use -Push to publish)'
}
