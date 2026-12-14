<#
.SYNOPSIS
Собирает доказательства состояния RU-патча OpenChamber.

.DESCRIPTION
Вызывает status/check/verify в машинном JSON, читает main.log и сохраняет
снимок в state\last-run-<stamp>.json (рядом со скриптами, в корне репозитория;
плюс last-run.json для guard). Ошибки в логе ищутся только после последнего
запуска приложения, поэтому старые падения не мешают новому отчёту.
Систему не меняет.

.PARAMETER Json
Вернуть машинный JSON.

.PARAMETER Note
Короткая заметка для отчёта.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\collect-ru-fix-evidence.ps1
#>
[CmdletBinding()]
param(
    [switch]$Json,
    [string]$Note = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Convert-JsonText {
    param([string]$Text)
    if (-not $Text) { return $null }
    $start = $Text.IndexOf('{')
    $end = $Text.LastIndexOf('}')
    if ($start -lt 0 -or $end -le $start) { return $null }
    try {
        return ($Text.Substring($start, $end + 1) | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Invoke-JsonScript {
    param([string]$File, [string[]]$ScriptArgs = @())
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $lines = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $File @ScriptArgs 2>&1 | ForEach-Object { "$_" })
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    return [pscustomobject]@{
        Code = [int]$code
        Text = ($lines -join "`n")
    }
}

function Get-LogInfo {
    param([string]$Path)
    $info = [ordered]@{
        path       = $Path
        exists     = $false
        lastStart  = $null
        version    = ''
        issueLines = @()
    }
    if (-not (Test-Path -LiteralPath $Path)) { return $info }
    $info.exists = $true

    $tail = @(Get-Content -LiteralPath $Path -Tail 4000 -ErrorAction SilentlyContinue)
    if ($tail.Count -eq 0) { return $info }
    $text = $tail -join "`n"

    $startMatches = [regex]::Matches($text, '\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3})\]\s+\[info\]\s+\[electron\]\s+app starting')
    if ($startMatches.Count -gt 0) {
        $info.lastStart = $startMatches[$startMatches.Count - 1].Groups[1].Value
    }

    $versionMatches = [regex]::Matches($text, "version:\s*'([0-9][0-9A-Za-z.\-]*)'")
    if ($versionMatches.Count -gt 0) {
        $info.version = $versionMatches[$versionMatches.Count - 1].Groups[1].Value
    }

    $startLine = -1
    if ($info.lastStart) {
        for ($i = 0; $i -lt $tail.Count; $i++) {
            if ($tail[$i] -match 'app starting' -and $tail[$i] -match [regex]::Escape($info.lastStart)) {
                $startLine = $i
            }
        }
    }
    $relevant = if ($startLine -ge 0) {
        @($tail[$startLine..($tail.Count - 1)])
    } else {
        @($tail)
    }
    $pattern = 'SyntaxError|Unexpected token|Cannot replace unreadable settings\.json|Cannot find module'
    $info.issueLines = @($relevant | Where-Object { $_ -match $pattern } | Select-Object -Last 20)
    return $info
}

try {
    $scripts = $PSScriptRoot
    $stateDir = Join-Path $PSScriptRoot '..\state'
    $runScript = Join-Path $scripts 'run-russian-patch.ps1'
    $verifyScript = Join-Path $scripts 'verify-ru-patch.ps1'
    $logPath = Join-Path $env:APPDATA 'OpenChamber\logs\main.log'
    $asar = Join-Path $env:LOCALAPPDATA 'Programs\@openchamberelectron\resources\app.asar'
    $settingsPath = Join-Path $env:USERPROFILE '.config\openchamber\settings.json'

    $statusResult = Invoke-JsonScript -File $runScript -ScriptArgs @('-Mode', 'status', '-Json')
    $checkResult = Invoke-JsonScript -File $runScript -ScriptArgs @('-Mode', 'check', '-Json')
    $verifyResult = Invoke-JsonScript -File $verifyScript -ScriptArgs @('-Json')

    $log = Get-LogInfo -Path $logPath
    $status = Convert-JsonText -Text $statusResult.Text
    $check = Convert-JsonText -Text $checkResult.Text
    $verify = Convert-JsonText -Text $verifyResult.Text

    $checkClean = ($checkResult.Code -eq 0 -and $check -and [bool]$check.clean)
    $verifyOk = ($verifyResult.Code -eq 0 -and $verify -and [bool]$verify.ok)
    $statusRu = ($status -and [bool]$status.serverLocaleRu -and [bool]$status.desktopLocaleRu)

    # settings.json locale: the patcher does not touch it; if it is not "ru",
    # the UI may fall back to English even when the bundles are patched.
    $settingsLocale = $null
    $settingsLocaleRu = $false
    if (Test-Path -LiteralPath $settingsPath) {
        try {
            $settingsObj = [IO.File]::ReadAllText($settingsPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
            $settingsLocale = [string]$settingsObj.locale
            $settingsLocaleRu = ($settingsLocale -eq 'ru')
        } catch {
            $settingsLocale = $null
        }
    }

    $logOk = ($log.issueLines.Count -eq 0)
    $ok = ($checkClean -and $verifyOk -and $statusRu -and $settingsLocaleRu -and $logOk)

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $report = [ordered]@{
        ok        = $ok
        timestamp = [DateTimeOffset]::Now.ToString('o')
        note      = $Note
        roleHint  = "$env:USERNAME@$env:COMPUTERNAME"
        version   = $log.version
        asar      = [ordered]@{
            path   = $asar
            exists = (Test-Path -LiteralPath $asar)
            bytes  = if (Test-Path -LiteralPath $asar) { (Get-Item -LiteralPath $asar).Length } else { 0 }
            sha256 = if (Test-Path -LiteralPath $asar) { (Get-FileHash -LiteralPath $asar -Algorithm SHA256).Hash.ToLowerInvariant() } else { '' }
        }
        status    = [ordered]@{
            code       = $statusResult.Code
            parsed     = [bool]$status
            cache      = if ($status) { $status.cachedTranslations } else { $null }
            pending    = if ($status) { $status.pendingTranslations } else { $null }
            installed  = if ($status) { $status.installedDictionary } else { $null }
            manual     = if ($status) { $status.manualOverrides } else { $null }
            serverRu   = if ($status) { [bool]$status.serverLocaleRu } else { $false }
            desktopRu  = if ($status) { [bool]$status.desktopLocaleRu } else { $false }
            text       = $statusResult.Text
        }
        settings  = [ordered]@{
            path   = $settingsPath
            exists = (Test-Path -LiteralPath $settingsPath)
            locale = $settingsLocale
            ru     = $settingsLocaleRu
        }
        check     = [ordered]@{
            code  = $checkResult.Code
            clean = $checkClean
            text  = $checkResult.Text
        }
        verify    = [ordered]@{
            code  = $verifyResult.Code
            ok    = $verifyOk
            text  = $verifyResult.Text
        }
        mainLog   = [ordered]@{
            path       = $log.path
            exists     = $log.exists
            lastStart  = $log.lastStart
            version    = $log.version
            issueLines = @($log.issueLines)
        }
    }

    if (-not (Test-Path -LiteralPath $stateDir)) {
        New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
    }
    $outFile = Join-Path $stateDir "last-run-$stamp.json"
    $report['evidenceFile'] = $outFile
    # Not $json: it would alias the [switch]$Json parameter and fail to bind the string.
    $jsonText = ($report | ConvertTo-Json -Depth 10) + "`n"
    [IO.File]::WriteAllText($outFile, $jsonText, (New-Object Text.UTF8Encoding($false)))
    [IO.File]::WriteAllText((Join-Path $stateDir 'last-run.json'), $jsonText, (New-Object Text.UTF8Encoding($false)))

    Get-ChildItem -LiteralPath $stateDir -Filter 'last-run-*.json' -File -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending |
        Select-Object -Skip 30 |
        Remove-Item -Force -ErrorAction SilentlyContinue

    if ($Json) {
        $report | ConvertTo-Json -Depth 10
    } else {
        Write-Output "EVIDENCE_OK: $outFile"
        Write-Output "  version: $($report.version)"
        Write-Output "  check clean: $checkClean  verify ok: $verifyOk  settings ru: $settingsLocaleRu  log issues: $($log.issueLines.Count)"
        Write-Output "  cache: $($report.status.cache)  pending: $($report.status.pending)  installed: $($report.status.installed)"
        Write-Output "  serverRu: $($report.status.serverRu)  desktopRu: $($report.status.desktopRu)"
        if ($log.issueLines.Count -gt 0) {
            Write-Output '  log issues (last):'
            foreach ($line in $log.issueLines) { Write-Output "    $line" }
        }
        if (-not $ok) { Write-Output 'EVIDENCE_NOT_OK' }
    }
} catch {
    if ($Json) {
        [ordered]@{ ok = $false; error = $_.Exception.Message } | ConvertTo-Json -Depth 5
    } else {
        Write-Output "ERROR: $($_.Exception.Message)"
        Write-Output "STACK: $($_.ScriptStackTrace)"
    }
    exit 1
}