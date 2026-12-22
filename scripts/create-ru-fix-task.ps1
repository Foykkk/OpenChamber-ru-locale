<#
.SYNOPSIS
Создаёт или обновляет запланированную задачу OpenChamber для фикса RU.

.DESCRIPTION
Пишет задачу в store текущего пользователя
(%USERPROFILE%\.config\openchamber\projects\path_<base64>.json) — задача
появляется в UI OpenChamber в разделе «Запланированные задачи» (chats).
Промпт задачи — стабильный вход: агент ищет папку репозитория, читает
AI-PROMPT.md и выполняет его инструкции. Репозиторий может лежать где угодно
(скачан/склонирован) — агент сам его найдёт, а если нет — спросит у
пользователя.

Запускать при закрытом OpenChamber: запущенное приложение может перезаписать
store своим in-memory списком при выходе. После записи — полностью перезапусти
OpenChamber, чтобы задача появилась в UI.

Скрипт идемпотентен: повторный запуск обновляет существующую задачу (id и
createdAt сохраняются), дублей не создаёт.

.PARAMETER DryRun
Показать путь и промпт, ничего не записывая.

.PARAMETER ProviderID
Провайдер модели исполнения задачи. По умолчанию — opencode.

.PARAMETER ModelID
Модель исполнения задачи. По умолчанию — big-pickle (бесплатная модель
OpenCode Big Pickle). Если недоступна — передай свою.

.PARAMETER Agent
Агент исполнения задачи. По умолчанию — build.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\create-ru-fix-task.ps1
#>
[CmdletBinding()]
param(
    [switch]$DryRun,

    [string]$ProviderID = 'opencode',

    [string]$ModelID = 'big-pickle',

    [string]$Agent = 'build'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$taskName = 'OpenChamber: фикс RU после обновления'

# Store key = chats path with forward slashes, base64url without padding.
$profilePath = ($env:USERPROFILE -replace '\\', '/').TrimEnd('/')
$chatsKey = "$profilePath/.config/openchamber/chats"
$encodedKey = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($chatsKey))
$encodedKey = $encodedKey.TrimEnd('=').Replace('+', '-').Replace('/', '_')
$storePath = Join-Path $env:USERPROFILE ".config\openchamber\projects\path_$encodedKey.json"

$prompt = @'
Починить OpenChamber после обновления: вернуть русскую локаль и убрать ошибки запуска (включая окно "A JavaScript error occurred in the main process").

Этот промпт — стабильный вход в инструмент openchamber-ru-locale. Действуй строго по порядку:
1) Найди на этой машине папку репозитория: в ней есть scripts\ru-fix.ps1 и AI-PROMPT.md.
   Ищи на рабочем столе, в папке «Загрузки» и в профиле пользователя. Если не найдёшь —
   спроси у пользователя, где лежит репозиторий openchamber-ru-locale.
2) Прочти файл AI-PROMPT.md в этой папке и выполни все его инструкции: проверка
   окружения, запуск scripts\ru-fix.ps1 -Mode auto и проверка результата.
   При RESTART_STARTED итог ищи в state/automatic-restart.log: VERIFIED и
   RESTART_WORKER_EXIT: 0 либо причина, по которой проверка остановилась.
3) В конце — отчитайся пользователю на русском: что сделано, нужен ли
   перезапуск, и напомни, что при следующем обновлении OpenChamber задачу можно
   запустить снова из «Запланированных задач» (раздел chats).

Жёсткие правила: не удаляй и не перезаписывай данные пользователя (opencode.db,
settings.json, preferences.json); не пересобирай app.asar через extract+pack; не
правь файлы установки вручную; ничего не публикуй и не отправляй данные наружу.
'@

$now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
$nextRun = [DateTimeOffset]::Parse('2099-01-01T00:00:00+03:00').ToUnixTimeMilliseconds()

$data = [ordered]@{ version = 1; scheduledTasks = @() }
if (Test-Path -LiteralPath $storePath) {
    $data = [IO.File]::ReadAllText($storePath, [Text.Encoding]::UTF8) | ConvertFrom-Json
    if ($null -eq $data.scheduledTasks) { $data.scheduledTasks = @() }
}

$old = @($data.scheduledTasks) | Where-Object { $_.name -eq $taskName } | Select-Object -First 1
$task = [ordered]@{
    id        = if ($old) { $old.id } else { [guid]::NewGuid().ToString() }
    name      = $taskName
    enabled   = $true
    schedule  = [ordered]@{
        kind     = 'once'
        date     = '2099-01-01'
        time     = '00:00'
        timezone = 'Europe/Moscow'
    }
    execution = [ordered]@{
        prompt     = $prompt.Trim()
        providerID = $ProviderID
        modelID    = $ModelID
        agent      = $Agent
    }
    state     = [ordered]@{
        createdAt  = if ($old) { $old.state.createdAt } else { $now }
        updatedAt  = $now
        lastStatus = 'idle'
        nextRunAt  = $nextRun
    }
}

$tasks = @(@($data.scheduledTasks) | Where-Object { $_.name -ne $taskName }) + @($task)
$payload = [ordered]@{ version = 1; scheduledTasks = $tasks }

if ($DryRun) {
    Write-Host "store: $storePath"
    Write-Host "replace: $([bool]$old); tasks: $($tasks.Count)"
    Write-Host "prompt chars: $($task.execution.prompt.Length)"
    Write-Host 'prompt preview:'
    Write-Host $task.execution.prompt
    return
}

$dir = Split-Path -Parent $storePath
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
if (Test-Path -LiteralPath $storePath) {
    $backup = "$storePath.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
    Copy-Item -LiteralPath $storePath -Destination $backup -Force
    Write-Host "backup: $backup"
}

$running = @(Get-Process -Name '*openchamber*' -ErrorAction SilentlyContinue)
if ($running.Count -gt 0) {
    Write-Host ('WARNING: OpenChamber is running on this PC (' + $running.Count + ' processes). The prompt is written to disk now, but the running app may overwrite the store on exit. If the prompt reverts after a restart, close OpenChamber, run this script again, and reopen.')
}

$json = $payload | ConvertTo-Json -Depth 8
[IO.File]::WriteAllText($storePath, $json + "`n", (New-Object Text.UTF8Encoding($false)))
$norm = $prompt.Trim() -replace "`r`n", "`n"
$hash = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($norm))).Replace('-', '').ToLowerInvariant()
Write-Host "task saved: $storePath"
Write-Host "action: $(if ($old) { 'updated' } else { 'created' })"
Write-Host "model: $ProviderID/$ModelID ($Agent)"
Write-Host "prompt hash: $hash"
Write-Host 'Now fully restart OpenChamber so the scheduled task appears in the UI.'
