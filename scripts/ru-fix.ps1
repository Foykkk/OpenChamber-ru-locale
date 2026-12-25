<#
.SYNOPSIS
Быстрый цикл RU-патча OpenChamber после обновления (home/work).

.DESCRIPTION
Единая точка входа для запланированной задачи. Единый источник инструкций,
процедур и самообучения — OpenChamber/locale/readme.md (читается первым).
  sync      синхронизация репозитория Projects штатным механизмом /sync
            (.opencode/scripts/sync.ps1) + проверка, что файлы поднялись
            (HEAD == origin/main, дерево OpenChamber/locale чистое).
  auto      sync -> backup -> exchange check -> status/check -> гейт перевода
            (pending>0: сетевая довередка uk->ru, прогресс в кэше; при недоборе
            RU_FIX_TRANSLATION_INCOMPLETE, exit 5 — не CLEAN/VERIFIED) ->
             offline patch при необходимости -> node --check -> evidence ->
             автоматический close/open в отдельном процессе. После
             перезапуска режим resume проверяет main.log, фиксирует VERIFIED
             и готовит черновик
            problems.md. Если синхронизация не прошла (RU_FIX_SYNC: FAILED)
            — патч не начинается.
  resume    продолжить уже применённый патч по pending.json, без sync и патча.
  diagnose  только диагностика, без изменений установки (без sync).
  apply     принудительно применить offline-патч и проверить (sync первым).
  verify    только node --check (asar + web bundles).
  report    evidence + черновик problems.md.
  publish   guard + prepare + publish (только OpenChamber/locale/**) +
            журнал изменений в readme.md и, где доступно, git pull на втором ПК.

Ничего не удаляет, asar не пересобирает. В режиме auto перезапускает только
процессы OpenChamber через locale/scripts/restart-openchamber.ps1.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File locale/scripts/ru-fix.ps1 -Mode auto
#>
# =============================================================================
# ru-fix.ps1 - single entry point: the whole RU-fix cycle for OpenChamber
#
# RESPONSIBILITY: one orchestrator for "restore the Russian locale and repair
#   the project store after an OpenChamber update". Owns the flow and its gates;
#   all heavy lifting lives in the scripts it calls. MUST NOT delete
#   opencode.db/settings.json/preferences.json, MUST NOT rebuild app.asar via
#   extract+pack, MUST NOT restart the app except through the restart worker.
# CALLED BY:      the scheduled OpenChamber task (prompt written by
#   create-ru-fix-task.ps1), the ru-fix.cmd double-click wrapper, the restart
#   worker (resume mode) and manually.
# CALLS:          .opencode/scripts/sync.ps1 (Sync-ProjectRepo),
#   backup-openchamber-config.ps1, repair-openchamber-projects.ps1,
#   ru-fix-exchange.ps1, run-russian-patch.ps1 (status/check/offline/patch),
#   verify-ru-patch.ps1, collect-ru-fix-evidence.ps1,
#   restart-openchamber.ps1 (via the worker), create-ru-fix-task.ps1 (remote,
#   over ssh).
# ENTRY POINTS:   -Mode sync|auto|resume|diagnose|apply|verify|report|publish
#   (dispatch: see the mode comments in the main flow); -Note labels the run;
#   -NoRemoteSync skips the ssh pull to the other PC; -Force; -RestartStartedAt
#   (resume only, passed by the worker).
# FLOW (auto):    preflight -> sync -> backup -> project metadata check ->
#   exchange check -> patch status/check -> translation completeness gate ->
#   offline patch -> verify -> pending.json -> evidence -> restart worker (a
#   separate process under the restart mutex; its verdict lands in
#   locale/state/automatic-restart.log). CLEAN = patch already current, no
#   restart needed.
# KEY OUTPUT:     markers parsed by the task prompt, the worker and the publish
#   guards: RU_FIX_SYNC: OK / RU_FIX_RESULT: synced|clean|needs patch /
#   PREFLIGHT_OK|FAILED / RESTART_STARTED / RESTART_PENDING / RESTART_REQUIRED /
#   VERIFY_OK|FAILED / VERIFIED / ГОТОВО / RU_FIX_TRANSLATION_INCOMPLETE.
#   Exit codes: 0 ok (CLEAN, RESTART_STARTED, resume VERIFIED, sync, publish);
#   1 generic failure (preflight, backup, verify, evidence, bad pending state);
#   2 needs patch / incomplete diagnose; 3 restart required or pending;
#   4 sync blocked, exchange mismatch, evidence not ok, install changed since
#   the patch; 5 translation incomplete (rate-limited - re-run later, the cache
#   resumes; never publish with pending>0).
# STATE:          locale/state/: ru-fix-*.log transcripts, automatic-restart.log
#   (worker verdict), restart-worker.pid, pending.json (the restart gate - its
#   createdAt decides whether a restart already happened; a manual app restart
#   can consume the store repair, bump it when that happens), last-run*.json
#   (written by the evidence collector); exchange/<role>/latest (publish).
# INVARIANTS:     sync must pass before any patching (stale files are forbidden);
#   publish only after VERIFIED; one restart worker at a time (mutex + pid file,
#   RESTART_WORKER_BLOCKED instead of a silent exit); native-command capture runs
#   under local Continue with exit-code decisions (PS-030); date parsing uses
#   the 4-arg TryParse overload (PS-029).
# MAINTENANCE:    see locale/notes/script-annotations.md. After any edit run the
#   parse check AND re-parse the embedded worker template inside
#   Start-RestartWorker (it is -f formatted with doubled braces; a broken
#   template only fails at worker runtime). Keep marker strings byte-identical -
#   the task prompt, the worker and the exchange guards parse them.
# =============================================================================
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet('sync', 'auto', 'resume', 'diagnose', 'apply', 'verify', 'report', 'publish')]
    [string]$Mode = 'auto',

    [string]$Note = '',

    [switch]$NoRemoteSync,

    [switch]$Force,

    [string]$RestartStartedAt = ''
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

# Полный лог каждого запуска — в locale/state/ (вне git). Transcript не
# критичен для работы: при сбое скрипт продолжает без лога.
$transcriptPath = $null
$transcriptStarted = $false
try {
    $transcriptPath = Join-Path $PSScriptRoot "..\state\ru-fix-$(Get-Date -Format 'yyyyMMdd-HHmmss').log"
    New-Item -ItemType Directory -Path (Split-Path $transcriptPath -Parent) -Force | Out-Null
    Start-Transcript -Path $transcriptPath -Force | Out-Null
    $transcriptStarted = $true
} catch {
    Write-Output "RU_FIX: transcript недоступен: $($_.Exception.Message)"
}

function Write-Step {
    # Section banner; the "== <title> ==" form is what greps of the
    # ru-fix-*.log transcripts look for to separate phases.
    param([string]$Message)
    Write-Output ''
    Write-Output "== $Message =="
}

function Write-Info {
    # Informational RU_FIX: line for non-fatal notes (skips, warnings, hints).
    # Fatal conditions go through Fail instead.
    param([string]$Message)
    Write-Output "RU_FIX: $Message"
}

function Fail {
    # Fatal verdict: prints RU_FIX_ERROR: <why> and exits 1. Use only when the
    # run must not continue; softer conditions get their own marker + exit code.
    param([string]$Message)
    Write-Output "RU_FIX_ERROR: $Message"
    exit 1
}

function Get-RepoRoot {
    # Resolve the repository root by walking up from this script's directory
    # until a .git is found. This covers both layouts: the internal Projects
    # monorepo (locale\scripts -> locale -> OpenChamber -> root) and the flat
    # public clone (scripts -> root). Git writes progress/warnings to stderr;
    # the capture runs under local Continue (PS-030) and failure means "not a
    # git repository".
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
    Fail "not a git repository (walked up from $PSScriptRoot)"
}

function Invoke-PS {
    # Run a child powershell.exe script and capture its merged output plus exit
    # code. Always under local Continue: native stderr under Stop would become
    # a terminating error (PS-030) and the child's own verdict would be lost -
    # callers decide by Code, never by exception presence.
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
    # Echo a captured child result (its Lines) so the transcript shows exactly
    # what the child printed.
    param($Result)
    foreach ($line in $Result.Lines) { Write-Output $line }
}

function Convert-JsonText {
    # Extract the first JSON object from captured child output (children may
    # print noise lines around their JSON); $null when nothing parses.
    param([string]$Text)
    if (-not $Text) { return $null }
    $start = $Text.IndexOf('{')
    $end = $Text.LastIndexOf('}')
    if ($start -lt 0 -or $end -le $start) { return $null }
    try {
        return ($Text.Substring($start, $end - $start + 1) | ConvertFrom-Json)
    } catch {
        return $null
    }
}

function Get-Role {
    # stripped for the public layout: no two-PC roles; a neutral token keeps
    # log/changelog calls working.
    return 'public'
}


function Get-AppLog {
    # Read the tail of OpenChamber's main.log and derive the restart facts:
    # lastStart ("app starting" line - restart detection compares against
    # pending.json createdAt), version, and issue lines matched ONLY after the
    # last start, so old crashes never pollute the new run's verdict.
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

function Convert-PendingDate {
    param($Value)
    # ConvertFrom-Json may hand back a DateTime object (engine-dependent), not a
    # string; and machine culture must not decide whether an ISO 8601 value parses.
    # Accept both shapes, parse strings invariantly.
    if ($Value -is [DateTimeOffset]) { return $Value }
    if ($Value -is [DateTime]) {
        $dt = [DateTime]$Value
        if ($dt.Kind -eq [DateTimeKind]::Utc) { return [DateTimeOffset]::new($dt) }
        return [DateTimeOffset]::new($dt, [DateTimeOffset]::Now.Offset)
    }
    $offset = [DateTimeOffset]::MinValue
    # The 3-argument TryParse(string, IFormatProvider, out) overload exists only in
    # .NET Core; Windows PowerShell 5.1 (.NET Framework) needs the 4-argument variant
    # with explicit DateTimeStyles — same semantics, invariant culture preserved.
    if ([DateTimeOffset]::TryParse([string]$Value, [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::None, [ref]$offset)) {
        return $offset
    }
    throw "unparseable pending date: '$Value' ($($Value.GetType().Name))"
}

function Test-RuFixPreflight {
    # Smoke-test the assumptions the destructive steps rely on, BEFORE any of
    # them: date parsing (the .NET-Core-only TryParse overload trap), the repair
    # toolchain and the store/settings paths the restart worker needs. On
    # failure the verdict names the missing piece and the application is left
    # untouched — no "app is dead but repair cannot run" state.
    $problems = @()

    foreach ($probe in @('2026-12-25T03:03:44.7771149+03:00', '2026-12-25 00:25:59.709')) {
        try { [void](Convert-PendingDate $probe) }
        catch { $problems += "Convert-PendingDate не парсит формат '$probe': $($_.Exception.Message)" }
    }

    $node = Get-Command node.exe -ErrorAction SilentlyContinue
    if (-not $node) { $problems += 'node.exe не найден (нужен патчу и ремонту store)' }
    $npm = Get-Command npm.cmd -ErrorAction SilentlyContinue
    $classic = Join-Path $env:TEMP 'openchamber-ru-fix-leveldb\node_modules\classic-level\index.js'
    if (-not $node -or (-not $npm -and -not (Test-Path -LiteralPath $classic))) {
        $problems += 'npm.cmd не найден и модуль classic-level отсутствует — repairs store нечем выполнить'
    }

    $settingsPath = Join-Path $env:USERPROFILE '.config\openchamber\settings.json'
    if (-not (Test-Path -LiteralPath $settingsPath -PathType Leaf)) {
        $problems += "settings.json отсутствует: $settingsPath (ремонт store строит его из settings.json)"
    }
    $leveldbPath = Join-Path $env:APPDATA 'OpenChamber\Local Storage\leveldb'
    if (-not (Test-Path -LiteralPath $leveldbPath -PathType Container)) {
        $problems += "desktop store (leveldb) отсутствует: $leveldbPath"
    }

    if ($problems.Count -gt 0) {
        Write-Output 'PREFLIGHT_FAILED:'
        foreach ($problem in $problems) { Write-Output "  - $problem" }
        exit 1
    }
    Write-Output 'PREFLIGHT_OK: даты, node/npm, пути store и settings проверены'
}

function Start-RestartWorker {
    # Spawn the detached restart worker (encoded command) under the
    # Local\OpenChamberRuFixRestart mutex: it prepares the repair tools, stops
    # the app family, rebuilds the project store, relaunches and then runs this
    # script in -Mode resume inside the same process; the verdict lands in
    # automatic-restart.log. RESTART_STARTED is NOT success - the run's outcome
    # must be read from that log (ГОТОВО/VERIFIED or RESTART_WORKER_EXIT).
    param([string]$RestartScript, [string]$FixScript, [string]$PendingPath)
    $continuationLog = Join-Path (Split-Path -Parent $PendingPath) 'automatic-restart.log'
    # Pass one encoded command; powershell.exe -File cannot bind array arguments.
    $command = @'
$ErrorActionPreference = 'Stop'
$log = '{0}'
$pidFile = Join-Path (Split-Path -Parent $log) 'restart-worker.pid'
$mutex = New-Object Threading.Mutex($false, 'Local\OpenChamberRuFixRestart')
if (-not $mutex.WaitOne(0)) {{
    # A stuck worker (e.g. parked on Read-Host after a failed restart) holds
    # the restart mutex; the old silent exit 0 gave the user nothing to act
    # on. Name the problem and the previous worker's PID instead.
    $stamp = [DateTimeOffset]::Now.ToString('o')
    $hint = 'предыдущий worker не найден - проверь окна PowerShell'
    if (Test-Path -LiteralPath $pidFile) {{
        $oldPid = 0
        if ([int]::TryParse((Get-Content -LiteralPath $pidFile -Raw), [ref]$oldPid)) {{
            if (Get-Process -Id $oldPid -ErrorAction SilentlyContinue) {{
                $hint = "предыдущий worker ещё жив (PID $oldPid); закрой его окно или Stop-Process -Id $oldPid и повтори запуск"
            }} else {{
                $hint = "прошлый worker завершён (PID $oldPid), но мьютекс всё ещё держится; проверь остатки процессов и повтори запуск"
            }}
        }}
    }}
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "$stamp RESTART_WORKER_BLOCKED: $hint"
    Write-Output "RESTART_WORKER_BLOCKED: $hint"
    Write-Output "Журнал: $log"
    exit 2
}}
Set-Content -LiteralPath $pidFile -Value $PID -Encoding UTF8
try {{
    if (-not (Test-Path -LiteralPath '{1}')) {{ exit 0 }}
    $startedAt = [DateTimeOffset]::Now.ToString('o')
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "$startedAt RESTART_WORKER_STARTED"
    Write-Output "=== Перезапуск OpenChamber ==="
    & '{2}' -GraceSeconds 15 -RepairDesktopProjectStore -ContinuationLog $log
    $code = $LASTEXITCODE
    if ($code -ne 0) {{
        Add-Content -LiteralPath $log -Encoding UTF8 -Value "RESTART_WORKER_EXIT: $code"
        Write-Output "Перезапуск не выполнен (код $code). Журнал: $log"
        Read-Host "Окно можно закрыть (сначала прочитай журнал)"
        exit $code
    }}
    Write-Output "=== Проверяю русский патч и завершаю цикл (resume) ==="
    & '{3}' -Mode resume -RestartStartedAt $startedAt *>&1 | Out-File -LiteralPath $log -Append -Encoding utf8 -Width 4096
    $code = $LASTEXITCODE
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "RESTART_WORKER_EXIT: $code"
    Write-Output "Готово (код $code). Журнал: $log"
    if ($code -eq 0) {{
        # The verdict lives in the log; close the window automatically so a
        # finished worker never sits on Read-Host holding the restart mutex.
        Write-Output "Окно закроется через 20 секунд. Журнал: $log"
        for ($i = 20; $i -gt 0; $i--) {{ Start-Sleep -Seconds 1 }}
    }} else {{
        Read-Host "Окно можно закрыть"
    }}
    exit $code
}} catch {{
    Add-Content -LiteralPath $log -Encoding UTF8 -Value "RESTART_WORKER_ERROR: $($_.Exception.Message)"
    Write-Output "Ошибка: $($_.Exception.Message)"
    Read-Host "Окно можно закрыть"
    exit 1
}} finally {{
    $mutex.ReleaseMutex()
    $mutex.Dispose()
}}
'@
    $parameters = @($continuationLog, $PendingPath, $RestartScript, $FixScript) |
        ForEach-Object { $_.Replace("'", "''") }
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(($command -f $parameters)))
    $worker = Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -ArgumentList "-NoProfile -ExecutionPolicy Bypass -EncodedCommand $encoded" -WindowStyle Normal -PassThru
    Write-Output "RESTART_STARTED: запущен отдельный процесс перезапуска и проверки (PID $($worker.Id))."
    Write-Output "Журнал: $continuationLog"
}

function Get-Evidence {
    # Run collect-ru-fix-evidence.ps1 with -Json and return Code/Json/Text.
    # Empty argument would reach the child powershell.exe as a dangling -Note
    # and fail binding (MissingArgument); never pass an empty note.
    param([string]$EvidenceScript, [string]$EvidenceNote)
    if ([string]::IsNullOrWhiteSpace($EvidenceNote)) { $EvidenceNote = 'ru-fix' }
    $result = Invoke-PS -File $EvidenceScript -ScriptArgs @('-Json', '-Note', $EvidenceNote)
    return [pscustomobject]@{
        Code = $result.Code
        Json = (Convert-JsonText -Text $result.Text)
        Text = $result.Text
    }
}

function Ensure-ProblemsDraft {
    # Create exchange/<role>/latest/problems.md from the evidence snapshot when
    # missing, so the VERIFIED gate always has a file to fill in (the runbook
    # requires a filled problems.md before publish). Never overwrites an
    # existing draft - the human-written content stays.
    param(
        [string]$ExchangeDir,
        [string]$Role,
        [string]$Version,
        $Evidence
    )
    $latest = Join-Path $ExchangeDir "$Role\latest"
    if (-not (Test-Path -LiteralPath $latest)) {
        New-Item -ItemType Directory -Path $latest -Force | Out-Null
    }
    $problems = Join-Path $latest 'problems.md'
    if (Test-Path -LiteralPath $problems) { return $problems }

    $cache = ''
    $pending = ''
    $installed = ''
    $serverRu = ''
    $desktopRu = ''
    $checkClean = ''
    $verifyOk = ''
    $logIssues = ''
    if ($Evidence) {
        $cache = [string]$Evidence.status.cache
        $pending = [string]$Evidence.status.pending
        $installed = [string]$Evidence.status.installed
        $serverRu = [string]$Evidence.status.serverRu
        $desktopRu = [string]$Evidence.status.desktopRu
        $checkClean = [string]$Evidence.check.clean
        $verifyOk = [string]$Evidence.verify.ok
        $logIssues = @($Evidence.mainLog.issueLines).Count
    }

    $body = @(
        "# $(Get-Date -Format 'yyyy-MM-dd') · $Role · $Version",
        '',
        '## Симптом',
        '- (заполни: что сломалось после обновления)',
        '',
        '## Причина',
        '- (заполни: что изменилось в сборке/патчере)',
        '',
        '## Решение',
        '- `ru-fix.ps1 -Mode auto` применил offline-патч и проверил синтаксис.',
        '',
        '## Проверки',
        "- check clean: $checkClean",
        "- verify ok: $verifyOk",
        "- log issues: $logIssues",
        "- cache/pending/installed: $cache/$pending/$installed",
        "- server/desktop ru: $serverRu/$desktopRu",
        '',
        '## Файлы',
        '- (заполни: бэкапы, конфиги, asar/bundle)'
    ) -join "`n"
    [IO.File]::WriteAllText($problems, $body + "`n", (New-Object Text.UTF8Encoding($false)))
    return $problems
}

function Add-Changelog {
    # Append one "- <date> · <role> · <version> · <note>" line under the
    # "<!-- changelog -->" marker in the readme (creating the section when the
    # marker is absent). Idempotent: an identical line is not added twice, so
    # repeated publish runs don't spam the changelog.
    param(
        [string]$DocFile,
        [string]$Role,
        [string]$Version,
        [string]$LineNote
    )
    if (-not (Test-Path -LiteralPath $DocFile)) { return }
    $text = [IO.File]::ReadAllText($DocFile, [Text.Encoding]::UTF8)
    $line = "- $(Get-Date -Format 'yyyy-MM-dd') · $Role · $Version · $LineNote"
    if ($text.Contains($line)) { return }
    $marker = '<!-- changelog -->'
    if ($text.Contains($marker)) {
        $index = $text.IndexOf($marker) + $marker.Length
        $text = $text.Insert($index, "`n$line")
    } else {
        $text = $text.TrimEnd() + "`n`n## Журнал изменений`n$line`n"
    }
    [IO.File]::WriteAllText($DocFile, $text, (New-Object Text.UTF8Encoding($false)))
}

function Sync-Remote {
    # stripped for the public layout: this tool has no second PC.
    param([string]$Role)
    Write-Info "remote sync skipped: public layout (no second PC)"
}


function Sync-ProjectRepo {
    <#
    Синхронизирует репозиторий Projects штатным механизмом /sync
    (.opencode/scripts/sync.ps1): stage -> commit -> git pull --rebase
    --autostash -> push. В отличие от голого git pull --ff-only, проходит
    даже при грязном дереве (autostash), поэтому не блокируется на втором ПК
    из-за незакоммиченных правок errors/ skills/ domain/. Затем проверяет,
    что файлы действительно поднялись: HEAD == origin/main и дерево
    OpenChamber/locale чистое.

    Статус кладёт в $script:RepoSyncOk ($true только при полной синхронизации).
    Сообщения пишет через Write-Output и вызывает их отдельным оператором:
    внутри условия if (Sync-ProjectRepo ...) поток сообщений съедается.
    #>
    param([string]$RepoRoot)

    $script:RepoSyncOk = $false
    $syncScript = Join-Path $RepoRoot '.opencode\scripts\sync.ps1'
    if (-not (Test-Path -LiteralPath $syncScript)) {
        Write-Info "sync script not found: $syncScript; skipping repo sync"
        $script:RepoSyncOk = $true
        return
    }

    Write-Step 'Repository sync (/sync mechanism)'
    # sync.ps1 resolves the repo from its current directory (git rev-parse),
    # so run it from the repo root regardless of where ru-fix.ps1 was launched.
    Push-Location -LiteralPath $RepoRoot
    try {
        $sync = Invoke-PS -File $syncScript -ScriptArgs @('-Mode', 'sync')
    } finally {
        Pop-Location
    }
    Show-Result $sync

    # sync.ps1 exits 0 even for SYNC_BLOCKED, so gate on the markers it prints,
    # not on the exit code. Success only when it actually reached SYNC_OK.
    if (-not ($sync.Text -match '(?m)^SYNC_OK')) {
        Write-Output 'RU_FIX_SYNC: FAILED'
        if ($sync.Text -match 'SYNC_BLOCKED|SYNC_ERROR|SYNC_CONFLICT') {
            Write-Info 'sync did not complete (SYNC_BLOCKED/ERROR/CONFLICT above); resolve it and re-run'
        } else {
            Write-Info "sync did not report SYNC_OK (exit $($sync.Code)); do not patch from stale files"
        }
        return
    }

    # Verify the files actually came up: local HEAD must not be behind origin,
    # and the locale tree we patch from must be clean (no half-applied state).
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $upstream = @(& git -C $RepoRoot rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>&1 | ForEach-Object { "$_" })
    $upstreamCode = $LASTEXITCODE
    $behind = -1
    if ($upstreamCode -eq 0 -and $upstream.Count -gt 0 -and $upstream[0]) {
        $counts = @(& git -C $RepoRoot rev-list --left-right --count "HEAD...$($upstream[0])" 2>&1 | ForEach-Object { "$_" })
        if ($counts -match '^\s*(\d+)\s+(\d+)') { $behind = [int]$Matches[2] }
    }
    $localeStatus = @(& git -C $RepoRoot status --porcelain -- 'OpenChamber/locale' 2>&1 | ForEach-Object { "$_" })
    $ErrorActionPreference = $previous

    if ($upstreamCode -ne 0) {
        Write-Output 'RU_FIX_SYNC: WARNING (no upstream; cannot verify HEAD is current)'
        $script:RepoSyncOk = $true
        return
    }
    if ($behind -gt 0) {
        Write-Output "RU_FIX_SYNC: FAILED ($behind commit(s) behind origin; files did not come up)"
        return
    }

    $dirtyLocale = @($localeStatus | Where-Object { $_ -and $_.Trim() })
    if ($dirtyLocale.Count -gt 0) {
        Write-Output 'RU_FIX_SYNC: FAILED (OpenChamber/locale tree is dirty after sync)'
        foreach ($line in ($dirtyLocale | Select-Object -First 10)) { Write-Output "  $line" }
        return
    }

    Write-Output 'RU_FIX_SYNC: OK (HEAD up to date with origin, locale tree clean)'
    $script:RepoSyncOk = $true
}

try {
    $repo = Get-RepoRoot
    # Layout: internal = <repo>\OpenChamber\locale (Projects monorepo); flat
    # public clone = the repository root is the locale root itself.
    $localeDir = Join-Path $repo 'OpenChamber\locale'
    if (-not (Test-Path -LiteralPath $localeDir)) { $localeDir = Split-Path -Parent $PSScriptRoot }
    $scripts = $PSScriptRoot
    $stateDir = Join-Path $localeDir 'state'
    $exchangeDir = Join-Path $localeDir 'exchange'
    $readme = Join-Path $localeDir 'readme.md'
    $runScript = Join-Path $scripts 'run-russian-patch.ps1'
    $exchangeScript = Join-Path $scripts 'ru-fix-exchange.ps1'
    $verifyScript = Join-Path $scripts 'verify-ru-patch.ps1'
    $backupScript = Join-Path $scripts 'backup-openchamber-config.ps1'
    $evidenceScript = Join-Path $scripts 'collect-ru-fix-evidence.ps1'
    $createTaskScript = Join-Path $scripts 'create-ru-fix-task.ps1'
    $projectsScript = Join-Path $scripts 'repair-openchamber-projects.ps1'
    $projectStoreScript = Join-Path $scripts 'repair-openchamber-project-store.cjs'
    $restartScript = Join-Path $scripts 'restart-openchamber.ps1'
    $pendingPath = Join-Path $stateDir 'pending.json'

    # exchangeScript is optional: it is the internal two-PC publish mechanism;
    # the flat public clone does not ship it and publish mode fails with a
    # pointer to scripts\publish-public.ps1 instead.
    foreach ($file in @($runScript, $verifyScript, $backupScript, $evidenceScript, $createTaskScript, $projectsScript, $projectStoreScript, $restartScript)) {
        if (-not (Test-Path -LiteralPath $file)) { Fail "missing script: $file" }
    }

    $role = Get-Role
    $version = ''
    $log = Get-AppLog
    if ($log.version) { $version = $log.version }
    Write-Output "RU_FIX: mode=$Mode role=$role repo=$repo"

    if ($Mode -in @('auto', 'resume', 'apply')) {
        Write-Step 'Preflight'
        Test-RuFixPreflight
    }

    if ($RestartStartedAt -and $Mode -ne 'resume') { Fail '-RestartStartedAt requires -Mode resume' }
    if ($Mode -eq 'resume' -and -not (Test-Path -LiteralPath $pendingPath)) {
        Fail 'no pending restart to resume'
    }

    if ($Mode -eq 'verify') {
        Write-Step 'Verify (node --check asar + bundles)'
        $verify = Invoke-PS -File $verifyScript
        Show-Result $verify
        if ($verify.Code -ne 0) { Fail 'verify failed' }
        exit 0
    }

    # Standalone sync: only bring the repo up to date, no patching.
    if ($Mode -eq 'sync') {
        Sync-ProjectRepo -RepoRoot $repo
        if ($script:RepoSyncOk) {
            Write-Output 'RU_FIX_RESULT: synced'
            exit 0
        }
        Write-Output 'RU_FIX_SYNC_BLOCKED: repo not synced; resolve sync and re-run -Mode sync'
        exit 4
    }

    # Task entry: sync FIRST, and only patch once the files are verified current.
    # A failed sync must not fall through to patching from stale files.
    if ($Mode -eq 'auto') {
        Sync-ProjectRepo -RepoRoot $repo
        if (-not $script:RepoSyncOk) {
            Write-Output 'RU_FIX_SYNC_BLOCKED: sync did not pass; patch NOT started. Resolve sync (see output above) and re-run -Mode auto.'
            exit 4
        }
    }

    if ($Mode -ne 'resume') {
        Write-Step 'Backup configs'
        $backup = Invoke-PS -File $backupScript
        Show-Result $backup
        if ($backup.Code -ne 0) { Fail 'backup failed' }
    }

    Write-Step 'Project folders and metadata'
    $projectMode = if ($Mode -in @('diagnose', 'resume')) { 'check' } else { 'auto' }
    $projectsResult = Invoke-PS -File $projectsScript -ScriptArgs @('-Mode', $projectMode, '-Json')
    Show-Result $projectsResult
    $projectsJson = Convert-JsonText -Text $projectsResult.Text
    if ($projectsResult.Code -ne 0 -or -not $projectsJson -or -not [bool]$projectsJson.ok) {
        Fail 'project folders or metadata are incomplete'
    }
    $projectsChanged = ([int]$projectsJson.repairedCount -gt 0)
    if ($projectsChanged) {
        Write-Output 'RU_FIX: project metadata repaired; restart required for the UI to reload projects'
    }

    if ($Mode -ne 'resume') {
        if (Test-Path -LiteralPath $exchangeScript) {
            Write-Step 'Exchange check (other PC package)'
            $exchangeCheck = Invoke-PS -File $exchangeScript -ScriptArgs @('-Mode', 'check')
            Show-Result $exchangeCheck
            if ($exchangeCheck.Code -ne 0) { Fail 'exchange check failed' }
        } else {
            Write-Info 'exchange check skipped: ru-fix-exchange.ps1 not present (public layout has no second PC)'
        }
    }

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
            Write-Output 'RU_FIX_RESULT: needs patch (run -Mode auto or -Mode apply)'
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
            Write-Output 'Re-run the task later — the cache resumes where it stopped. Do not publish until pending=0.'
            exit 5
        }
        if ($pendingAfter -lt 0) { Fail 'status after translation failed' }
        Write-Output 'RU_FIX_TRANSLATION_COMPLETE: every uk string has a ru translation'
        $needsPatch = $true
    }

    if ($Mode -eq 'apply' -or ($Mode -eq 'auto' -and ($needsPatch -or $projectsChanged))) {
        if ($needsPatch) {
            $running = @(Get-Process -Name 'OpenChamber' -ErrorAction SilentlyContinue)
            if ($running.Count -gt 0) {
                Write-Output "RU_FIX_NOTE: OpenChamber запущен ($($running.Count) процесс(ов)) — патч ляжет на диск и подхватится только после полного перезапуска."
            }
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
            role      = $role
            version   = $version
            lastStart = $logAfter.lastStart
            note      = $Note
            check     = $check
        }
        if (-not (Test-Path -LiteralPath $stateDir)) {
            New-Item -ItemType Directory -Path $stateDir -Force | Out-Null
        }
        [IO.File]::WriteAllText($pendingPath, (($pending | ConvertTo-Json -Depth 8) + "`n"), (New-Object Text.UTF8Encoding($false)))

        Write-Step 'Evidence (restart pending)'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'apply+verify ok (restart pending)' })
        if ($evidence.Code -eq 0 -and $evidence.Json) {
            Write-Output "evidence: $($evidence.Json.evidenceFile)"
        } else {
            Write-Output $evidence.Text
        }

        if ($Mode -eq 'auto') {
            Start-RestartWorker -RestartScript $restartScript -FixScript $PSCommandPath -PendingPath $pendingPath
            exit 0
        }

        Write-Output ''
        Write-Output 'RESTART_REQUIRED: для этого режима нужен полный перезапуск OpenChamber.'
        exit 3
    }

    # Verdict path for auto/resume: wait for the restart marker in main.log
    # (30s when launched by the worker with -RestartStartedAt), then evidence ->
    # VERIFIED + problems draft; when nothing restarted yet (no worker flag)
    # spawn the restart worker instead. A manual app restart that consumed the
    # pending state shows up here as "not restarted" - the runbook says to bump
    # pending.json createdAt rather than debug the loop.
    if ($Mode -in @('auto', 'resume')) {
        if ($Mode -eq 'resume' -and ($needsPatch -or [int]$status.pendingTranslations -gt 0)) {
            Write-Output 'VERIFY_FAILED: установка изменилась; нужен новый запуск -Mode auto.'
            exit 4
        }
        $pending = $null
        if (Test-Path -LiteralPath $pendingPath) {
            try {
                $pending = [IO.File]::ReadAllText($pendingPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
                if (-not $pending) { Fail 'pending restart state is empty' }
                $created = Convert-PendingDate $pending.createdAt
            } catch {
                Fail "invalid pending restart state: $($_.Exception.Message)"
            }
        }

        if ($pending) {
            if ($RestartStartedAt) {
                $restartStarted = Convert-PendingDate $RestartStartedAt
                if ($restartStarted -gt $created) { $created = $restartStarted }
            }
            $deadline = [DateTime]::UtcNow.AddSeconds(30)
            do {
                $log = Get-AppLog
                $started = [DateTime]::MinValue
                $restarted = $log.lastStart -and [DateTime]::TryParseExact(
                    $log.lastStart, 'yyyy-MM-dd HH:mm:ss.fff', [Globalization.CultureInfo]::InvariantCulture,
                    [Globalization.DateTimeStyles]::None, [ref]$started
                ) -and $started -gt $created.LocalDateTime
                if ($restarted -or -not $RestartStartedAt -or [DateTime]::UtcNow -ge $deadline) { break }
                Start-Sleep -Seconds 1
            } while ($true)

            if (-not $restarted) {
                if (-not $RestartStartedAt) {
                    Start-RestartWorker -RestartScript $restartScript -FixScript $PSCommandPath -PendingPath $pendingPath
                    exit 0
                }
                Write-Step 'Evidence (restart still pending)'
                $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote 'restart still pending'
                if ($evidence.Code -eq 0 -and $evidence.Json) {
                    Write-Output "evidence: $($evidence.Json.evidenceFile)"
                }
                Write-Output 'RESTART_PENDING: после перезапуска в main.log не появилась новая запись о запуске.'
                Write-Output 'Дальше: проверь окно worker-а и automatic-restart.log; если worker завис — убей его (PID в locale/state/restart-worker.pid) и повтори -Mode auto.'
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
                Write-Output 'Дальше: смотри locale/state/last-run-*.json (какая проверка не ok). Если проекты сломаны — выполни restart-openchamber.ps1 -RepairDesktopProjectStore при закрытом приложении, либо обнови createdAt в pending.json и повтори -Mode auto.'
                exit 4
            }

            if ($log.version) { $version = $log.version }
            $problems = Ensure-ProblemsDraft -ExchangeDir $exchangeDir -Role $role -Version $version -Evidence $evidence.Json
            $verifiedPath = Join-Path $stateDir ("verified-" + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json')
            Copy-Item -LiteralPath $pendingPath -Destination $verifiedPath -Force
            Remove-Item -LiteralPath $pendingPath -Force

            Write-Output ''
            Write-Output "VERIFIED: $problems"
            Write-Output 'ГОТОВО: локаль, запуск и проекты проверены после перезапуска.'
            Write-Output 'Дальше: заполни problems.md, допиши урок в раздел «Самообучение» locale/readme.md и выполни -Mode publish.'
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

    if ($Mode -eq 'report') {
        Write-Step 'Verify before report'
        $verify = Invoke-PS -File $verifyScript
        Show-Result $verify
        if ($verify.Code -ne 0) { Fail 'verify failed; do not report as success' }

        Write-Step 'Evidence'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'report' })
        if ($evidence.Code -ne 0 -or -not $evidence.Json) {
            Write-Output $evidence.Text
            Fail 'evidence failed'
        }
        if (-not $evidence.Json.ok) {
            Write-Output 'EVIDENCE_NOT_OK: сначала устрани ошибки check/verify/log'
            exit 4
        }
        $problems = Ensure-ProblemsDraft -ExchangeDir $exchangeDir -Role $role -Version $version -Evidence $evidence.Json
        Write-Output "evidence: $($evidence.Json.evidenceFile)"
        Write-Output "problems: $problems"
        Write-Output 'RU_FIX_NEXT: заполни problems.md, допиши урок в locale/readme.md (раздел «Самообучение»), затем -Mode publish'
        exit 0
    }

    if ($Mode -eq 'publish') {
        if (-not (Test-Path -LiteralPath $exchangeScript)) {
            Fail 'publish needs ru-fix-exchange.ps1 (internal two-PC flow); the public repository publishes via scripts\publish-public.ps1 instead'
        }
        Write-Step 'Verify before publish'
        $verify = Invoke-PS -File $verifyScript
        Show-Result $verify
        if ($verify.Code -ne 0) { Fail 'verify failed; publish stopped' }

        Write-Step 'Evidence before publish'
        $evidence = Get-Evidence -EvidenceScript $evidenceScript -EvidenceNote $(if ($Note) { $Note } else { 'publish' })
        if ($evidence.Code -ne 0 -or -not $evidence.Json) {
            Write-Output $evidence.Text
            Fail 'evidence failed'
        }
        if (-not $evidence.Json.ok) {
            Write-Output 'EVIDENCE_NOT_OK: publish stopped'
            exit 4
        }
        if (@($evidence.Json.mainLog.issueLines).Count -gt 0) {
            Fail 'main.log has issues; publish stopped'
        }

        $problems = Join-Path $exchangeDir "$role\latest\problems.md"
        if (-not (Test-Path -LiteralPath $problems)) {
            Fail "problems.md missing: $problems (run -Mode report first)"
        }
        $ageHours = ((Get-Date) - (Get-Item -LiteralPath $problems).LastWriteTime).TotalHours
        if ($ageHours -gt 8 -and -not $Force) {
            Fail "problems.md is stale ($([int]$ageHours)h); update it or use -Force"
        }

        Write-Step 'Add changelog to readme'
        Add-Changelog -DocFile $readme -Role $role -Version $version -LineNote $(if ($Note) { $Note } else { 'publish' })
        Write-Output "readme: $readme"

        Write-Step 'Prepare exchange package'
        $prepare = Invoke-PS -File $exchangeScript -ScriptArgs @('-Mode', 'prepare', '-Note', $(if ($Note) { $Note } else { 'ru fix verified' }))
        Show-Result $prepare
        if ($prepare.Code -ne 0) { Fail 'exchange prepare failed' }

        Write-Step 'Publish (commit + push only OpenChamber/locale/**)'
        $publish = Invoke-PS -File $exchangeScript -ScriptArgs @('-Mode', 'publish', '-Note', $(if ($Note) { $Note } else { 'ru fix verified' }))
        Show-Result $publish
        if ($publish.Code -ne 0) { Fail 'exchange publish failed' }

        if (-not $NoRemoteSync) {
            Write-Step 'Sync second PC'
            Sync-Remote -Role $role
        }

        Write-Output ''
        Write-Output 'PUBLISHED: тело задачи и скрипты ушли в git.'
        exit 0
    }

    Fail "unknown mode: $Mode"
} catch {
    Write-Output "RU_FIX_ERROR: $($_.Exception.Message)"
    exit 1
} finally {
    if ($transcriptStarted) {
        try { Stop-Transcript | Out-Null } catch { }
    }
}
