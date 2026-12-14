<#
.SYNOPSIS
Делает безопасный бэкап конфигов OpenChamber перед патчем RU-локали.

.DESCRIPTION
Копирует settings.json и preferences.json рядом с исходником, проверяет
SHA-256 копии и разбирает JSON. Если самая свежая копия уже совпадает по
хэшу, новый бэкап не создаётся — повторные запуски не плодят мусор.

.PARAMETER Json
Вернуть машинный JSON.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/backup-openchamber-config.ps1
#>
[CmdletBinding()]
param(
    [switch]$Json
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Get-Sha256Hex {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

try {
    $cfg = Join-Path $env:USERPROFILE '.config\openchamber'
    $targets = @('settings.json', 'preferences.json')
    $result = @()

    foreach ($name in $targets) {
        $src = Join-Path $cfg $name
        if (-not (Test-Path -LiteralPath $src)) {
            $result += [ordered]@{
                name     = $name
                action   = 'missing'
                source   = $src
                backup   = $null
                locale   = $null
                projects = $null
            }
            continue
        }

        $raw = [IO.File]::ReadAllText($src, [Text.Encoding]::UTF8)
        $obj = $raw | ConvertFrom-Json
        $locale = ''
        if ($obj.PSObject.Properties['locale']) { $locale = [string]$obj.locale }
        $projects = $null
        if ($obj.PSObject.Properties['projects']) { $projects = @($obj.projects).Count }
        $hash = Get-Sha256Hex -Path $src

        $latest = Get-ChildItem -LiteralPath $cfg -Filter "$name.bak-*" -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending |
            Select-Object -First 1
        if ($latest -and ((Get-Sha256Hex -Path $latest.FullName) -eq $hash)) {
            $result += [ordered]@{
                name     = $name
                action   = 'unchanged'
                source   = $src
                backup   = $latest.FullName
                locale   = $locale
                projects = $projects
                sha256   = $hash
            }
            continue
        }

        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $dst = Join-Path $cfg "$name.bak-$stamp"
        Copy-Item -LiteralPath $src -Destination $dst -Force
        if ((Get-Sha256Hex -Path $dst) -ne $hash) {
            throw "backup hash mismatch: $dst"
        }
        $result += [ordered]@{
            name     = $name
            action   = 'created'
            source   = $src
            backup   = $dst
            locale   = $locale
            projects = $projects
            sha256   = $hash
        }
    }

    if ($Json) {
        [ordered]@{ ok = $true; files = $result } | ConvertTo-Json -Depth 6
    } else {
        foreach ($r in $result) {
            if ($r.action -eq 'missing') {
                Write-Output "BACKUP_MISSING: $($r.source)"
            } elseif ($r.action -eq 'unchanged') {
                Write-Output "BACKUP_SKIP: $($r.backup) (unchanged)"
            } else {
                $extra = if ($null -ne $r.projects) {
                    " locale=$($r.locale) projects=$($r.projects)"
                } else {
                    " locale=$($r.locale)"
                }
                Write-Output "BACKUP_OK: $($r.backup)$extra"
            }
        }
    }
} catch {
    if ($Json) {
        [ordered]@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Depth 5
    } else {
        Write-Output "ERROR: $($_.Exception.Message)"
    }
    exit 1
}
