<#
.SYNOPSIS
Быстрый цикл RU-патча OpenChamber после обновления (локальная машина).

.DESCRIPTION
Единая точка входа для восстановления русской локали OpenChamber.
После автообновления OpenChamber подменяет app.asar и web-бандлы стоковыми —
русский интерфейс (UI, меню, трей, контекстное меню) пропадает. Этот скрипт:
  auto      backup -> status/check -> гейт перевода (pending>0: сетевая
            довередка uk->ru, прогресс в кэше data\ru-translations.json;
            при недоборе RU_FIX_TRANSLATION_INCOMPLETE, exit 5 — не CLEAN) ->
            offline patch при необходимости -> node --check -> evidence ->
            ожидание перезапуска. После перезапуска при повторном запуске сам
            проверяет main.log и фиксирует VERIFIED.
  diagnose  только диагностика, без изменений установки.
  apply     принудительно применить offline-патч и проверить.
  verify    только node --check (asar + web bundles).

Ничего не удаляет, asar не пересобирает, OpenChamber не перезапускает.
Все пути берутся от расположения скриптов — можно запускать из любой точки.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\ru-fix.ps1 -Mode auto
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('auto', 'diagnose', 'apply', 'verify')]
    [string]$Mode = 'auto',

    [string]$Note = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Write-Step {
    param([string]$Message)
    Write-Output ''
    Write-Output "== $Message =="
}

function Write-Info {
    param([string]$Message)
    Write-Output "RU_FIX: $Message"
}

function Fail {
    param([string]$Message)
    Write-Output "RU_FIX_ERROR: $Message"
    exit 1
}

function Invoke-PS {
    param([string]$File, [string[]]$ScriptArgs = @())
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $lines = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $File @ScriptArgs 2>&1 | ForEach-Object { "$_" })
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    return [pscustomobject]@{
        Code  = [int]$code
        Lines = $lines
        Text  = ($lines -join "`n")
    }
}

function Show-Result {
    param($Result)
    foreach ($line in $Result.Lines) { Write-Output $line }
}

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

function Get-AppLog {
    $path = Join-Path $env:APPDATA 'OpenChamber\logs\main.log'
    $info = [ordered]@{
        path       = $path
        exists     = $false
        lastStart  = $null
        version    = ''
        issueLines = @()
    }
    if (-not (Test-Path -LiteralPath $path)) { return $info }
    $info.exists = $true

    $tail = @(Get-Content -LiteralPath $path -Tail 4000 -ErrorAction SilentlyContinue)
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

function Get-Evidence {
    param([string]$EvidenceScript, [string]$EvidenceNote)
    # Empty argument would reach the child powershell.exe as a dangling -Note
    # and fail binding (MissingArgument); never pass an empty note.
    if ([string]::IsNullOrWhiteSpace($EvidenceNote)) { $EvidenceNote = 'ru-fix' }
    $result = Invoke-PS -File $EvidenceScript -ScriptArgs @('-Json', '-Note', $EvidenceNote)
    return [pscustomobject]@{
        Code = $result.Code
        Json = (Convert-JsonText -Text $result.Text)
        Text = $result.Text
    }
}

try {
    $root = Split-Path -Parent $PSScriptRoot
    $scripts = $PSScriptRoot
    $stateDir = Join-Path $root 'state'
    $runScript = Join-Path $scripts 'run-russian-patch.ps1'
    $verifyScript = Join-Path $scripts 'verify-ru-patch.ps1'
    $backupScript = Join-Path $scripts 'backup-openchamber-config.ps1'
    $evidenceScript = Join-Path $scripts 'collect-ru-fix-evidence.ps1'
    $restartScript = Join-Path $scripts 'restart-openchamber.ps1'

    foreach ($file in @($runScript, $verifyScript, $backupScript, $evidenceScript, $restartScript)) {
        if (-not (Test-Path -LiteralPath $file)) { Fail "missing script: $file" }
    }

    $log = Get-AppLog
    $version = ''
    if ($log.version) { $version = $log.version }
    Write-Output "RU_FIX: mode=$Mode"

    if ($Mode -eq 'verify') {
        Write-Step 'Verify (node --check asar + bundles)'
        $verify = Invoke-PS -File $verifyScript
        Show-Result $verify
        if ($verify.Code -ne 0) { Fail 'verify failed' }
        exit 0
    }

    Write-Step 'Backup configs'
    $backup = Invoke-PS -File $backupScript
    Show-Result $backup
    if ($backup.Code -ne 0) { Fail 'backup failed' }

    Write-Step 'Patch status'
    $statusResult = Invoke-PS -File $runScript -ScriptArgs @('-Mode', 'status', '-Json')
    $status = Convert-JsonText -Text $statusResult.Text
    if ($statusResult.Code -ne 0 -or -not $status) {
        Show-Result $statusResult
        Fail 'status JSON failed'
    }
    Write-Output ("cached={0} pending={1} installed={2} serverRu={3} desktopRu={4}" -f $status.cachedTranslations, $status.pendingTranslations, $status.installedDictionary, $status.serverLocaleRu, $status.desktopLocaleRu)
    if ([int]$status.pendingTranslations -gt 0) {
        Write-Output ("untranslated: {0} string(s) без ru-перевода — UI откатывается на английский" -f [int]$status.pendingTranslations)
        foreach ($sample in @($status.uncoveredSample | Select-Object -First 8)) { Write-Output "  $sample" }
    }

    Write-Step 'Patch check'
    $checkResult = Invoke-PS -File $runScript -ScriptArgs @('-Mode', 'check', '-Json')
    $check = Convert-JsonText -Text $checkResult.Text
    if ($checkResult.Code -ne 0 -or -not $check) {
        Show-Result $checkResult
        Fail 'check JSON failed'
    }
    $needsPatch = -not [bool]$check.clean
    Write-Output "clean=$($check.clean) asarNeeded=$($check.asarNeeded) stateChanged=$($check.stateChanged)"

    if ($Mode -eq 'diagnose') {
        Write-Step 'Evidence (no app changes)'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'diagnose' })
        if ($evidence.Code -ne 0 -or -not $evidence.Json) {
            Write-Output $evidence.Text
            Fail 'evidence failed'
        }
        Write-Output "evidence: $($evidence.Json.evidenceFile)"
        Write-Output "ok=$($evidence.Json.ok) checkClean=$($evidence.Json.check.clean) verifyOk=$($evidence.Json.verify.ok) logIssues=$(@($evidence.Json.mainLog.issueLines).Count)"
        if ($needsPatch) {
            Write-Output 'RU_FIX_RESULT: needs patch (run -Mode auto)'
            exit 2
        }
        if (-not $evidence.Json.ok) {
            Write-Output 'RU_FIX_RESULT: evidence not ok'
            exit 4
        }
        Write-Output 'RU_FIX_RESULT: clean'
        exit 0
    }

    # Translation completeness gate (auto/apply). New OpenChamber versions add
    # uk dictionary entries; until their uk->ru translation is cached, the UI
    # falls back to English for those keys (new settings items and the like).
    # Complete the cache over the network first — it resumes from ru-translations
    # and stops on Google rate limits. Never report clean/verified while strings
    # remain untranslated: exit 5 with the uncovered list instead.
    if (($Mode -eq 'auto' -or $Mode -eq 'apply') -and [int]$status.pendingTranslations -gt 0) {
        Write-Step 'Complete translations (network; resumes from cache)'
        $net = Invoke-PS -File $runScript -ScriptArgs @('-Mode', 'patch')
        Show-Result $net
        $statusAfter = Invoke-PS -File $runScript -ScriptArgs @('-Mode', 'status', '-Json')
        $statusAfterJson = Convert-JsonText -Text $statusAfter.Text
        $pendingAfter = if ($statusAfterJson) { [int]$statusAfterJson.pendingTranslations } else { -1 }
        if ($pendingAfter -gt 0) {
            Write-Output "RU_FIX_TRANSLATION_INCOMPLETE: $pendingAfter strings still untranslated (rate limit); progress is cached in ru-translations.json"
            foreach ($sample in @($statusAfterJson.uncoveredSample | Select-Object -First 8)) { Write-Output "  $sample" }
            Write-Output 'Re-run later — the cache resumes where it stopped.'
            exit 5
        }
        if ($pendingAfter -lt 0) { Fail 'status after translation failed' }
        Write-Output 'RU_FIX_TRANSLATION_COMPLETE: every uk string has a ru translation'
        $needsPatch = $true
    }

    if ($Mode -eq 'apply' -or ($Mode -eq 'auto' -and $needsPatch)) {
        if ($needsPatch) {
            Write-Step 'Apply offline patch'
            $apply = Invoke-PS -File $runScript -ScriptArgs @('-Mode', 'offline')
            Show-Result $apply
            if ($apply.Code -ne 0) { Fail 'offline patch failed' }
        } else {
            Write-Info 'patch already clean, skipping offline apply'
        }

        Write-Step 'Verify (node --check asar + bundles)'
        $verify = Invoke-PS -File $verifyScript
        Show-Result $verify
        if ($verify.Code -ne 0) { Fail 'verify failed' }

        $logAfter = Get-AppLog
        if ($logAfter.version) { $version = $logAfter.version }
        $pending = [ordered]@{
            createdAt = [DateTimeOffset]::Now.ToString('o')
            version   = $version
            lastStart = $logAfter.lastStart
            note      = $Note
            check     = $check
        }
        if (-not (Test-Path -LiteralPath $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        }
        $pendingPath = Join-Path $stateDir 'pending.json'
        [IO.File]::WriteAllText($pendingPath, (($pending | ConvertTo-Json -Depth 8) + "`n"), (New-Object Text.UTF8Encoding($false)))

        Write-Step 'Evidence (restart pending)'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'apply+verify ok (restart pending)' })
        if ($evidence.Code -eq 0 -and $evidence.Json) {
            Write-Output "evidence: $($evidence.Json.evidenceFile)"
        } else {
            Write-Output $evidence.Text
        }

        if ($Mode -eq 'auto') {
            $continuationLog = Join-Path $stateDir 'automatic-restart.log'
            $restart = Invoke-PS -File $restartScript -ScriptArgs @(
                '-RepairDesktopProjectStore',
                '-AfterScript', $PSCommandPath,
                '-AfterArguments', '-Mode', 'auto', '-Note', 'automatic post-restart verification',
                '-ContinuationLog', $continuationLog
            )
            Show-Result $restart
            if ($restart.Code -ne 0) { Fail 'automatic restart failed' }
            Write-Output 'RESTART_STARTED: OpenChamber закрыт и открыт автоматически; проекты восстановлены перед запуском.'
            exit 0
        }
        Write-Output ''
        Write-Output 'RESTART_REQUIRED: полностью перезапусти OpenChamber или запусти scripts\restart-openchamber.ps1 -RepairDesktopProjectStore.'
        exit 3
    }

    if ($Mode -eq 'auto') {
        $pendingPath = Join-Path $stateDir 'pending.json'
        $pending = $null
        if (Test-Path -LiteralPath $pendingPath) {
            try {
                $pending = [IO.File]::ReadAllText($pendingPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
            } catch {
                $pending = $null
            }
        }

        if ($pending) {
            $restarted = $false
            if ($log.lastStart) {
                if (-not $pending.lastStart) {
                    $restarted = $true
                } elseif ($log.lastStart -ne $pending.lastStart) {
                    $restarted = $true
                } else {
                    try {
                        $created = [DateTimeOffset]::Parse($pending.createdAt)
                        $started = [DateTime]::ParseExact($log.lastStart, 'yyyy-MM-dd HH:mm:ss.fff', [Globalization.CultureInfo]::InvariantCulture)
                        if ($started -gt $created.LocalDateTime) { $restarted = $true }
                    } catch {
                        $restarted = $false
                    }
                }
            }

            if (-not $restarted) {
                Write-Step 'Evidence (restart still pending)'
                $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote 'restart still pending'
                if ($evidence.Code -eq 0 -and $evidence.Json) {
                    Write-Output "evidence: $($evidence.Json.evidenceFile)"
                }
                Write-Output 'RESTART_PENDING: перезапусти OpenChamber полностью и запусти -Mode auto снова.'
                exit 3
            }

            if (@($log.issueLines).Count -gt 0) {
                Write-Step 'Evidence (restart errors)'
                $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote 'restart errors'
                if ($evidence.Code -eq 0 -and $evidence.Json) {
                    Write-Output "evidence: $($evidence.Json.evidenceFile)"
                }
                Write-Output 'RESTART_ERRORS: main.log содержит ошибки после перезапуска:'
                foreach ($line in $log.issueLines) { Write-Output "  $line" }
                exit 4
            }

            Write-Step 'Evidence (post-restart)'
            $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'post-restart clean' })
            if ($evidence.Code -ne 0 -or -not $evidence.Json) {
                Write-Output $evidence.Text
                Fail 'evidence failed'
            }
            Write-Output "evidence: $($evidence.Json.evidenceFile)"
            if (-not $evidence.Json.ok) {
                Write-Output 'VERIFY_FAILED: evidence not ok after restart'
                exit 4
            }

            $verifiedPath = Join-Path $stateDir ("verified-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json')
            Copy-Item -LiteralPath $pendingPath -Destination $verifiedPath -Force
            Remove-Item -LiteralPath $pendingPath -Force

            Write-Output ''
            Write-Output 'VERIFIED: русская локаль восстановлена и проверена после перезапуска.'
            Write-Output 'ГОТОВО: локаль, запуск и проекты проверены после автоматического перезапуска.'
            Write-Output 'Готово. При следующем обновлении OpenChamber запусти -Mode auto ещё раз.'
            exit 0
        }

        Write-Step 'Evidence (clean state)'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'no patch needed' })
        if ($evidence.Code -ne 0 -or -not $evidence.Json) {
            Write-Output $evidence.Text
            Fail 'evidence failed'
        }
        Write-Output "evidence: $($evidence.Json.evidenceFile)"
        if (-not $evidence.Json.ok) {
            Write-Output 'EVIDENCE_NOT_OK: check/verify/settings/log не чистые'
            exit 4
        }
        Write-Output 'CLEAN: патч актуален, перезапуск не требуется.'
        exit 0
    }

    Fail "unknown mode: $Mode"
} catch {
    Write-Output "RU_FIX_ERROR: $($_.Exception.Message)"
    exit 1
}
