#!/usr/bin/env python3
"""Add a real Russian locale to the installed OpenChamber web UI.

The patch is idempotent and safe to re-run after an OpenChamber update:
it locates the current i18n bundle by its markers, registers ``ru`` in the
locale list / normalizer / loader and writes a standalone dictionary file.
Most strings come from the human-made Ukrainian locale, translated to Russian
and cached locally; RU entries override the automatic translation. Missing
strings fall back to the built-in English ones.

Usage (from the project root):
    python locale/scripts/patch-russian-locale.py --status
    python locale/scripts/patch-russian-locale.py --check
    python locale/scripts/patch-russian-locale.py --offline
    python locale/scripts/patch-russian-locale.py
    python locale/scripts/patch-russian-locale.py --verify [--limit=N] [--keys=a,b] [--offline] [--json]

Annotation block (see locale/notes/script-annotations.md):
    RESPONSIBILITY: locate the current i18n bundle in app.asar + web-dist by
        markers (not by version-specific names), register ``ru``, write the
        standalone dictionaries (ru-openchamber.js / ru-openchamber-copy.js),
        keep the translation cache (data/ru-translations.json) and the
        verification record (data/ru-verification.json). Idempotent; re-runnable
        after updates. MUST NOT delete user data; backups go to backups/
        openchamber-web-dist (the only .bak per name is the pre-patch original).
    CALLED BY:     run-russian-patch.ps1 (all modes); ru-fix.ps1 gates on its
        exit code and JSON status.
    KEY OUTPUT:    --status/--check print counters and clean flags that
        collect-ru-fix-evidence.ps1 parses as JSON; markers feed the readme
        runbook (ukSourceKeys, dictionaryCoverage, installedDictionary,
        fullyTranslated).
    INVARIANTS:    the uk dictionary extractor must stay quote-agnostic
        (2.12.0 minifier switched values to backticks - losing that broke the
        patch down to 3 keys, see locale/exchange/work/latest/problems.md);
        translation network calls respect the provider ledger/day caps and
        cache-first resumption (RU_FIX_TRANSLATION_INCOMPLETE re-runs later).
    MAINTENANCE:   python -m py_compile after edits; keep the docstring above
        truthful.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

ASSETS = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Programs"
    / "@openchamberelectron"
    / "resources"
    / "web-dist"
    / "assets"
)
ROOT = Path(__file__).resolve().parents[1]
BACKUPS = ROOT / "backups" / "openchamber-web-dist"
ASAR = ASSETS.parent.parent / "app.asar"
RU_ASSET = "ru-openchamber.js"
RU_COPY_ASSET = "ru-openchamber-copy.js"
RU_COPY_SOURCE = ROOT / "data" / RU_COPY_ASSET
TRANSLATION_CACHE = ROOT / "data" / "ru-translations.json"
EN_TRANSLATION_CACHE = ROOT / "data" / "ru-en-translations.json"
VERIFICATION_FILE = ROOT / "data" / "ru-verification.json"
AI_OVERRIDES_FILE = ROOT / "data" / "ru-ai-overrides.json"
STATE_FILE = ROOT / "state" / "ru-patch-state.json"
TRANSLATE_LEDGER = ROOT / "state" / "translate-queue.json"
TRANSLATE_LOCAL_CONFIG = ROOT / "state" / "ru-local.json"
EXT_LOCALE_SECRET = ROOT.parent / "ext-locale" / "data" / "ext-local.json"
OMNIROUTE_CONFIG = Path.home() / ".config" / "opencode" / "opencode.json"
TRANSLATE_URL = "https://translate.google.com/translate_a/single"
TRANSLATE_CLIENTS = ("gtx", "at", "chrome")
DEEPL_URLS = (
    "https://api-free.deepl.com/v2/translate",
    "https://api.deepl.com/v2/translate",
)
TRANSLATE_WORKERS = 4
TRANSLATE_RETRIES = 3
MAX_TRANSLATE_FAILURES = 20
# Sanity floor for the extracted Ukrainian source dictionary. A real
# OpenChamber build ships thousands of locale keys; an extraction that
# collapses to far fewer means the extractor no longer matches the build's
# code style, and every metric derived from it would look "consistent"
# with its own broken output. This floor is the one invariant checked
# against an absolute value, not against the extractor itself.
MIN_UK_SOURCE_KEYS = 5000
PLACEHOLDER_RE = re.compile(r"\{[^{}\n]+\}|\$\{[^}\n]+\}|`[^`\n]+`|<[^<>\n]+>")
CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
# Markers shared by the stable and canary builds. Minified variable names
# and quote styles change between releases, so only source-level literals
# are used here. INTL/COPY keep one marker set per known build generation
# (a set = all literals must appear in one file); sets are tried in order
# and the first one that matches wins, so a stale install and a fresh one
# stay patchable by the same script.
I18N_MARKERS = (
    "openchamber.i18n.v1",
    "common.language.english",
    "navigator.languages",
    'import("./zh-CN-',
)
INTL_MARKER_SETS = (
    ('en:"en-US"', "getIntlLocale", "LOCALES"),
    ("en:`en-US`", "de:`de-DE`"),
)
COPY_MARKER_SETS = (
    ('draftTitle:{everyday:', "netDeletionCommit", 'new Set(["en"])'),
    ("Let's pretend they never existed.",),
)

# Russian strings are adapted from the human-made Ukrainian locale and the
# English source. Technical names (Git, MCP, worktree, Mini Chat) stay as is.
RU = {
    # Mode switcher labels are deliberately kept in English (user decision).
    # RU wins over cached/AI overrides in all_strings().
    "agents.builtin.build": "Build",
    "agents.builtin.plan": "Plan",
    "common.loading": "Загрузка...",
    "common.unavailable": "Недоступно",
    "common.image.loading": "Загрузка изображения",
    "common.image.loadFailed": "Не удалось загрузить изображение",
    "common.image.retry": "Повторить",
    "common.date.today": "Сегодня",
    "common.date.yesterday": "Вчера",
    "common.relative.justNow": "Только что",
    "common.relative.minutesAgoShort": "{count} мин назад",
    "common.relative.hoursAgoShort": "{count} ч назад",
    "common.relative.daysAgoShort": "{count} дн назад",
    "common.relative.weeksAgoShort": "{count} нед назад",
    "common.language.russian": "Русский",
    "header.actions.backAria": "Назад",
    "header.actions.newSessionAria": "Новая сессия",
    "header.actions.openSessionsAria": "Открыть сессии",
    "header.actions.openAppMenuAria": "Открыть меню OpenChamber",
    "header.actions.openAppMenu": "Меню OpenChamber",
    "header.actions.newMiniChatAria": "Открыть новое окно Mini Chat",
    "header.actions.openSessionMiniChatAria": "Открыть текущую сессию в Mini Chat",
    "header.actions.openSessionsWithShortcut": "Открыть сессии ({shortcut})",
    "header.actions.newSessionWithShortcut": "Новая сессия ({shortcut})",
    "chat.chatInput.placeholder.chat": "Планируйте, создавайте или спрашивайте. @ — упоминание, $ — навыки, / — команды",
    "chat.chatInput.placeholder.chatCompact": "Планируйте, создавайте или спрашивайте",
    "chat.chatInput.placeholder.selectSession": "Выберите или создайте сессию, чтобы начать общение",
    "chat.chatInput.placeholder.shell": "Введите команду оболочки...",
    "chat.chatInput.actions.addAttachment": "Добавить вложение",
    "chat.chatInput.actions.attachFiles": "Прикрепить файлы",
    "chat.chatInput.actions.commands": "Команды",
    "chat.chatInput.actions.modelAgentSettings": "Настройки модели и агента",
    "chat.chatInput.actions.sendMessageAria": "Отправить сообщение",
    "chat.chatInput.actions.stopGeneratingAria": "Остановить генерацию",
    "chat.chatInput.actions.queueMessageAria": "Поставить сообщение в очередь",
    "chat.chatInput.permissionMode.ask": "Разрешения: спрашивать каждый раз",
    "chat.chatInput.permissionMode.auto": "Разрешения: принимать всё",
    "chat.chatInput.permissionMode.safety": "Разрешения: безопасный режим, спрашивать только перед рискованными действиями",
    "chat.chatInput.worktrees": "Worktree",
    "chat.chatInput.worktreeQuick": "Быстрый worktree",
    "chat.chatInput.worktreeCustom": "Новый worktree…",
    "chat.chatInput.branch": "Ветка",
    "chat.chatInput.projectRoot": "Корень проекта",
    "chat.chatInput.context.more": "Ещё {count}",
    "chat.chatInput.context.showLess": "Свернуть",
    "chat.chatInput.chooseProject": "Выбрать проект",
    "chat.chatInput.waitingForOpenCode": "Ожидание OpenCode…",
    "chat.chatInput.waitingForOpenCodeHint": "Сообщение отправится, как только OpenCode запустится",
    "settings.page.about.title": "О приложении",
    "settings.page.agents.title": "Агенты",
    "settings.page.appearance.title": "Внешний вид",
    "settings.page.behavior.title": "Поведение",
    "settings.page.chat.title": "Чат",
    "settings.page.commands.title": "Команды",
    "settings.page.extensions.title": "Расширения",
    "settings.page.general.title": "Общие",
    "settings.page.git.title": "Git",
    "settings.page.integrations.title": "Интеграции",
    "settings.page.magicPrompts.title": "Магические промпты",
    "settings.page.mcp.title": "MCP",
    "settings.page.notifications.title": "Уведомления",
    "settings.page.plugins.title": "Плагины",
    "settings.page.projects.title": "Проекты",
    "settings.page.promptTemplates.title": "Шаблоны промптов",
    "settings.page.providers.title": "Провайдеры",
    "settings.page.remoteInstances.title": "Удалённые инстансы",
    "settings.page.routing.title": "Маршрутизация",
    "settings.page.sessions.title": "Сессии",
    "settings.page.shortcuts.title": "Горячие клавиши",
    "settings.page.skills.title": "Навыки",
    "settings.page.skillsCatalog.title": "Каталог навыков",
    "settings.page.snippets.title": "Сниппеты",
    "settings.page.tunnel.title": "Внешний туннель",
    "settings.page.usage.title": "Использование",
    "settings.page.voice.title": "Голос",
    "settings.page.webSearch.title": "Поиск в интернете",
    "settings.common.actions.cancel": "Отмена",
    "settings.common.actions.clear": "Очистить",
    "settings.common.actions.close": "Закрыть",
    "settings.common.actions.copyAll": "Копировать всё",
    "settings.common.actions.create": "Создать",
    "settings.common.actions.delete": "Удалить",
    "settings.common.actions.duplicate": "Дублировать",
    "settings.common.actions.import": "Импортировать",
    "settings.common.actions.rename": "Переименовать",
    "settings.common.actions.reset": "Сбросить",
    "settings.common.actions.saveChanges": "Сохранить изменения",
    "settings.common.actions.saving": "Сохранение...",
    "settings.layout.sessions.sidebar.title": "Боковая панель",
    "commandPalette.input.placeholder": "Поиск файлов, сессий, команд...",
    "commandPalette.description": "Поиск файлов, сессий и команд.",
    "commandPalette.empty.noResults": "Ничего не найдено.",
    "commandPalette.empty.searchingFiles": "Поиск файлов...",
    "commandPalette.footer.close": "закрыть",
    "commandPalette.footer.navigate": "навигация",
    "commandPalette.footer.open": "открыть",
    "commandPalette.group.commands": "Команды",
    "commandPalette.group.files": "Файлы",
    "commandPalette.group.messages": "Сообщения",
    "commandPalette.group.openFiles": "Открытые файлы",
    "commandPalette.group.projects": "Проекты",
    "commandPalette.group.sessions": "Сессии",
    "commandPalette.group.settings": "Настройки",
    "commandPalette.item.addProject": "Добавить проект",
    "commandPalette.item.newSession": "Новая сессия",
    "commandPalette.item.openSettings": "Открыть настройки...",
    "commandPalette.item.openArchive": "Открыть архив сессий",
    "commandPalette.item.toggleSidebar": "Переключить боковую панель",
    "commandPalette.item.toggleTerminal": "Переключить терминал",
    "commandPalette.item.reloadUi": "Перезагрузить интерфейс",
    "commandPalette.messages.byAgent": "Ответ агента",
    "commandPalette.messages.byYou": "Ваше сообщение",
    "commandPalette.messages.inReasoning": "Размышление",
    "commandPalette.messages.loadMore": "Загрузить ещё",
    "sessions.sidebar.activity.chatsEmpty": "Чатов пока нет.",
    "sessions.sidebar.activity.chatsTitle": "Чаты",
    "sessions.sidebar.activity.pagesTitle": "Страницы",
    "sessions.sidebar.activity.pinnedTitle": "Закреплённые",
    "sessions.sidebar.activity.projectsTitle": "Проекты",
    "sessions.sidebar.bulkActions.archive": "В архив",
    "sessions.sidebar.bulkActions.delete": "Удалить",
    "sessions.sidebar.bulkActions.moveToFolder": "Переместить в папку",
    "sessions.sidebar.bulkActions.restore": "Восстановить",
    "sessions.sidebar.bulkActions.selectedCount": "Выбрано: {count}",
    "sessions.sidebar.dialogs.cancel": "Отмена",
    "sessions.sidebar.dialogs.archiveSession.title": "Отправить сессию в архив?",
    "sessions.sidebar.dialogs.deleteSession.title": "Удалить сессию?",
    "sessions.sidebar.dialogs.neverAsk": "Больше не спрашивать",
    "helpDialog.item.openSettings": "Открыть настройки",
    "helpDialog.item.createNewSession": "Создать новую сессию",
    "helpDialog.item.focusChatInput": "Фокус на поле ввода чата",
    "helpDialog.item.openCommandPalette": "Открыть палитру команд",
    "helpDialog.item.showKeyboardShortcuts": "Показать горячие клавиши (это окно)",
    "helpDialog.item.toggleSessionSidebar": "Переключить панель сессий",
    "helpDialog.item.toggleTerminalDock": "Переключить панель терминала",
    "settings.openchamber.desktopNetwork.field.quakeModeShortcutDescription": "Показывайте или скрывайте главное окно из любого места рабочего стола, даже если OpenChamber не в фокусе. По умолчанию Ctrl+`, но это никогда не конфликтует с Win+` в Windows Terminal.",
    "chat.agentStatus.read.count": "читает {count, plural, one {# файл} few {# файла} many {# файлов} other {# файла}}",
    "chat.agentStatus.edit.count": "редактирует {count, plural, one {# файл} few {# файла} many {# файлов} other {# файла}}",
    "chat.agentStatus.skill.count": "подключает {count, plural, one {# навык} few {# навыка} many {# навыков} other {# навыка}}",
    # Visible rail/sidebar labels: keep them Russian even when the translation
    # cache is incomplete or Google starts returning 429 again.
    "settings.common.sidebar.searchPlaceholder": "Поиск",
    "sessions.sidebar.activity.pagesTitle": "Страницы",
    "sourceBoard.title": "Issues и PR",
    "sessions.sidebar.header.actions.scheduledTasks": "Запланированные задачи",
    "sessions.scheduledTasks.dialog.title": "Запланированные задачи",
    "sessions.scheduledTasks.dialog.nextRun.label": "Далее",
    "chat.questionCard.next": "Далее",
    "sessions.sidebar.nav.archive": "Архив",
    "sessions.archivePage.title": "Архив",
    "sessions.sidebar.header.actions.searchSessions": "Поиск сессий",
    "sessions.archivePage.searchPlaceholder": "Поиск архивных сессий",
    # Settings pages the user reads most often. Some Ukrainian source strings
    # are still English, so they need explicit Russian translations.
    "chat.workStatus.section.workflows": "Рабочие процессы",
    "contextPanel.mode.workflows": "Рабочие процессы",
    "settings.openchamber.tools.name.workflow": "Рабочие процессы",
    "settings.openchamber.tools.field.agentWorkflowTool": "Инструмент рабочих процессов",
    "settings.openchamber.tools.field.agentWorkflowToolAria": "Инструмент рабочих процессов",
    "settings.openchamber.tools.field.agentWorkflowToolSummary": "Распределяет большие задачи между многими агентами в фоне. Каждый запуск ждёт вашего одобрения, если вы не разрешили запускам стартовать самостоятельно.",
    "settings.openchamber.tools.workflowAutoApprove.label": "Запускать без моего одобрения",
    "settings.openchamber.defaults.field.fallbackModel": "Резервная модель",
    "settings.openchamber.defaults.field.fallbackThinking": "Мышление резервной модели",
    "settings.openchamber.defaults.usageLimits.accountSwitching": "Переключение аккаунтов настраивается для каждого провайдера в разделе «Провайдеры».",
    "settings.openchamber.visual.section.followUpBehavior": "Поведение следующих сообщений",
    "settings.openchamber.visual.section.followUpBehaviorAria": "Поведение следующих сообщений",
    "settings.openchamber.visual.field.followUpBehaviorAria": "Поведение следующих сообщений: {option}",
    "settings.openchamber.visual.option.followUpBehavior.steer.label": "Перенаправить",
    "settings.openchamber.visual.option.followUpBehavior.queue.label": "В очередь",
    "settings.notifications.pullRequests.label": "Pull request-ы, которые вы сливаете",
    "settings.notifications.pullRequests.info": "Уведомлять о слиянии, закрытии, удалении pull request из очереди слияния и неудачных проверках.",
    "usageStats.openAction": "Статистика",
    "usageStats.title": "Статистика",
    # Ukrainian "год" abbreviates "hour" (1 год = 1 hour), but Russian "год"
    # means "year". The uk->ru pipeline carried the abbreviation through
    # verbatim (Google left it unchanged), producing "1год" for "1 час".
    # These overrides win over any cache value, including a poisoned one.
    "settings.openchamber.spaces.idleStop.hours": "час",
    "settings.openchamber.defaults.sessionWarming.duration.60": "1 час",
    "settings.openchamber.defaults.sessionWarming.duration.120": "2 часа",
    "settings.openchamber.defaults.sessionWarming.duration.180": "3 часа",
    "chat.timeline.relative.hoursAgo": "{count} ч назад",
    "common.relative.hoursAgoCompact": "{count}ч",
    "common.duration.hoursMinutesCompact": "{hours}ч {minutes}мин",
    "common.duration.daysHoursCompact": "{days}дн {hours}ч",
}

# Offline fallback used when translation is unavailable or the network is down.
# Online translation from the human-made Ukrainian locale is the primary source.
UK_TO_RU = {
    "Застосунок": "Приложение",
    "застосунок": "приложение",
    "застосунку": "приложения",
    "застосунки": "приложения",
    "застосунків": "приложений",
    "Налаштування": "Настройки",
    "налаштування": "настройки",
    "налаштувань": "настроек",
    "налаштуванню": "настройкам",
    "налаштуваннями": "настройками",
    "Зберегти зміни": "Сохранить изменения",
    "зберегти зміни": "сохранить изменения",
    "Зберегти": "Сохранить",
    "зберегти": "сохранить",
    "Збереження": "Сохранение",
    "збереження": "сохранение",
    "Видалити": "Удалить",
    "видалити": "удалить",
    "Видалення": "Удаление",
    "видалення": "удаление",
    "Створити": "Создать",
    "створити": "создать",
    "Створення": "Создание",
    "створення": "создание",
    "Сесію": "Сессию",
    "сесію": "сессию",
    "Сесія": "Сессия",
    "сесія": "сессия",
    "сесії": "сессии",
    "сесій": "сессий",
    "Повідомлення": "Сообщение",
    "повідомлення": "сообщение",
    "повідомлень": "сообщений",
    "Відкрити": "Открыть",
    "відкрити": "открыть",
    "Відкрийте": "Откройте",
    "Закрити": "Закрыть",
    "закрити": "закрыть",
    "Скасувати": "Отмена",
    "скасувати": "отменить",
    "Пошук": "Поиск",
    "пошук": "поиск",
    "Користувач": "Пользователь",
    "користувач": "пользователь",
    "користувача": "пользователя",
    "Дозволи": "Разрешения",
    "дозволи": "разрешения",
    "Помилка": "Ошибка",
    "помилка": "ошибка",
    "помилки": "ошибки",
    "помилок": "ошибок",
    "Не вдалося": "Не удалось",
    "не вдалося": "не удалось",
    "Виберіть": "Выберите",
    "вибрати": "выбрать",
    "Вибрати": "Выбрать",
    "вибрано": "выбрано",
    "Вміст": "Содержимое",
    "вміст": "содержимое",
    "Шлях": "Путь",
    "шлях": "путь",
    "Зображення": "Изображение",
    "зображення": "изображение",
    "Посилання": "Ссылка",
    "посилання": "ссылка",
    "команди": "команды",
    "Навичка": "Навык",
    "навички": "навыки",
    "навичок": "навыков",
    "Розширення": "Расширение",
    "розширення": "расширение",
    "Плагін": "Плагин",
    "плагін": "плагин",
    "провайдери": "провайдеры",
    "Інтеграція": "Интеграция",
    "інтеграція": "интеграция",
    "інтеграції": "интеграции",
    "Сповіщення": "Уведомление",
    "сповіщення": "уведомление",
    "сповіщень": "уведомлений",
    "Зовнішній вигляд": "Внешний вид",
    "Поведінка": "Поведение",
    "поведінка": "поведение",
    "Гарячі клавіші": "Горячие клавиши",
    "Мова": "Язык",
    "мова": "язык",
    "Загальні": "Общие",
    "Проєкт": "Проект",
    "проєкт": "проект",
    "проєкти": "проекты",
    "проєкту": "проекта",
    "проєктів": "проектов",
    "Вікно": "Окно",
    "вікно": "окно",
    "Термінал": "Терминал",
    "термінал": "терминал",
    "Надіслати": "Отправить",
    "надіслати": "отправить",
    "Завантаження": "Загрузка",
    "завантаження": "загрузка",
    "Завантажити": "Загрузить",
    "завантажити": "загрузить",
    "Спробувати": "Попробовать",
    "спробувати": "попробовать",
    "Повторити": "Повторить",
    "повторити": "повторить",
    "Скинути": "Сбросить",
    "скинути": "сбросить",
    "Перейменувати": "Переименовать",
    "Копіювати": "Копировать",
    "копіювати": "копировать",
    "Додати": "Добавить",
    "додати": "добавить",
    "Перемістити": "Переместить",
    "Архівувати": "Архивировать",
    "архівувати": "архивировать",
    "Архів": "Архив",
    "архів": "архив",
    "Відновити": "Восстановить",
    "відновити": "восстановить",
    "Закріплені": "Закреплённые",
    "закріплені": "закреплённые",
    "Відключити": "Отключить",
    "відключити": "отключить",
    "Увімкнути": "Включить",
    "увімкнути": "включить",
    "Увімкнено": "Включено",
    "увімкнено": "включено",
    "Вимкнено": "Отключено",
    "Підключення": "Подключение",
    "підключення": "подключение",
    "Підключити": "Подключить",
    "підключити": "подключить",
    "Оновлення": "Обновление",
    "оновлення": "обновление",
    "Оновити": "Обновить",
    "оновити": "обновить",
    "Перезавантажити": "Перезагрузить",
    "перезавантажити": "перезагрузить",
    "Зміни": "Изменения",
    "зміни": "изменения",
    "Змінити": "Изменить",
    "змінити": "изменить",
    "Підтвердити": "Подтвердить",
    "підтвердити": "подтвердить",
    "Попередження": "Предупреждение",
    "попередження": "предупреждение",
    "Примітка": "Примечание",
    "Опис": "Описание",
    "опис": "описание",
    "Назва": "Название",
    "назва": "название",
    "Категорія": "Категория",
    "Список": "Список",
    "список": "список",
    "Порожньо": "Пусто",
    "Немає результатів": "Нет результатов",
    "Результатів не знайдено": "Результатов не найдено",
    "Зараз": "Сейчас",
    "зараз": "сейчас",
    "Сьогодні": "Сегодня",
    "сьогодні": "сегодня",
    "Учора": "Вчера",
    "учора": "вчера",
    "Тому": "Назад",
    "тому": "назад",
    "Щойно": "Только что",
    "щойно": "только что",
    "Припинити": "Остановить",
    "припинити": "остановить",
    "Продовжити": "Продолжить",
    "продовжити": "продолжить",
    "Запустити": "Запустить",
    "запустити": "запустить",
    "Виконати": "Выполнить",
    "виконати": "выполнить",
    "Сканування": "Сканирование",
    "Перевірка": "Проверка",
    "перевірка": "проверка",
    "Перевірити": "Проверить",
    "перевірити": "проверить",
    "Виправлення": "Исправление",
    "Підтримка": "Поддержка",
    "Триває": "Выполняется",
    "Завершено": "Завершено",
    "завершено": "завершено",
    "Відмена": "Отмена",
    "Пропустити": "Пропустить",
    "пропустити": "пропустить",
    "Показати": "Показать",
    "показати": "показать",
    "Сховати": "Скрыть",
    "сховати": "скрыть",
    "Змінити": "Изменить",
    "Очистити": "Очистить",
    "очистити": "очистить",
    "Скопіювати": "Скопировать",
    "скопіювати": "скопировать",
    "Вставити": "Вставить",
    "вставити": "вставить",
    "Вирізати": "Вырезать",
}
def uk_dictionary_path() -> Path | None:
    """Return the freshest built-in Ukrainian dictionary bundle."""
    candidates = [p for p in ASSETS.glob("uk-*.js") if p.stat().st_size > 100_000]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.stat().st_size))


def _read_js_string(text: str, pos: int) -> tuple[str | None, int]:
    """Read one JS string literal (any quote style) starting at ``pos``.

    ``pos`` points just past the preceding ``:``. Returns ``(value, next)``
    or ``(None, pos)`` when the next token is not a string literal. Minified
    i18n dictionaries switch their value quote style between releases
    (2.11.x: ``"key":"value"``, 2.12.x: ``"key":`value``), so a single fixed
    pattern cannot cover every build generation.
    """
    n = len(text)
    while pos < n and text[pos] in " \t\r\n":
        pos += 1
    if pos >= n:
        return None, pos
    quote = text[pos]
    if quote not in ('"', "'", "`"):
        return None, pos
    i = pos + 1
    out: list[str] = []
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                break
            esc = text[i + 1]
            if esc == "u":
                if text[i + 2 : i + 3] == "{":
                    end = text.index("}", i + 3)
                    out.append(chr(int(text[i + 3 : end], 16)))
                    i = end + 1
                    continue
                out.append(chr(int(text[i + 2 : i + 6], 16)))
                i += 6
                continue
            if esc == "x":
                out.append(chr(int(text[i + 2 : i + 4], 16)))
                i += 4
                continue
            out.append(_JS_ESCAPES.get(esc, esc))
            i += 2
            continue
        if ch == quote:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return None, pos


_UK_KEY_RE = re.compile(
    r'(?:"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'|`((?:[^`\\]|\\.)*)`)\s*:'
)


def load_uk_dictionary() -> dict[str, str]:
    """Read the built-in human-made Ukrainian dictionary from JS assets.

    Tolerant to the value quote style so the same script keeps working
    across build generations (double-quoted in 2.11.x, backtick-quoted in
    2.12.x). Keys stay dotted identifiers; values are extracted with
    ``_read_js_string`` which handles all three quote styles.
    """
    path = uk_dictionary_path()
    if path is None:
        return {}
    text = path.read_text(encoding="utf-8", errors="ignore")
    result: dict[str, str] = {}
    for match in _UK_KEY_RE.finditer(text):
        if match.group(1) is not None:
            key = match.group(1)
        elif match.group(2) is not None:
            key = match.group(2)
        elif match.group(3) is not None:
            key = match.group(3)
        else:
            continue
        key = _js_unescape(key)
        if not re.fullmatch(r"[\w.\-]+", key):
            continue
        value, _ = _read_js_string(text, match.end())
        if value is not None:
            result[key] = value
    return result


_JS_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
}


def _js_unescape(value: str) -> str:
    """Decode JavaScript string escapes that JSON does not know."""
    out: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        char = value[index]
        if char != "\\" or index + 1 >= length:
            out.append(char)
            index += 1
            continue
        escaped = value[index + 1]
        if escaped in _JS_ESCAPES:
            out.append(_JS_ESCAPES[escaped])
            index += 2
        elif escaped == "x" and index + 3 < length:
            out.append(chr(int(value[index + 2 : index + 4], 16)))
            index += 4
        elif escaped == "u":
            if value[index + 2 : index + 3] == "{":
                end = value.index("}", index + 3)
                out.append(chr(int(value[index + 3 : end], 16)))
                index = end + 1
            else:
                out.append(chr(int(value[index + 2 : index + 6], 16)))
                index += 6
        elif escaped == "\n":
            index += 2
        else:
            out.append(escaped)
            index += 2
    return "".join(out)


class _JsLiteralParser:
    """Resolve a minified JS object literal containing spread identifiers."""

    def __init__(self, text: str, pos: int, defs: dict[str, dict]):
        self.s = text
        self.i = pos
        self.defs = defs

    def _skip_ws(self) -> None:
        while self.i < len(self.s) and self.s[self.i] in " \t\r\n":
            self.i += 1

    def _read_string(self) -> str:
        quote = self.s[self.i]
        if quote not in "\"'`":
            raise ValueError(f"string expected at {self.i}")
        j = self.i + 1
        escaped = False
        while j < len(self.s):
            char = self.s[j]
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                break
            j += 1
        else:
            raise ValueError(f"unterminated string at {self.i}")
        raw = self.s[self.i : j + 1]
        self.i = j + 1
        if quote == '"':
            try:
                return json.loads(raw)
            except ValueError:
                return _js_unescape(raw[1:-1])
        inner = raw[1:-1]
        if quote == "`" and "${" in inner:
            raise ValueError(f"template interpolation at {self.i}")
        return _js_unescape(inner)

    def _read_ident(self) -> str:
        match = re.match(r"[A-Za-z_$][\w$]*", self.s[self.i :])
        if not match:
            raise ValueError(f"identifier expected at {self.i}")
        self.i += match.end()
        return match.group(0)

    def _resolve_chain(self, chain: list[str], before: int) -> dict:
        name = chain[0]
        if name in self.defs:
            value = self.defs[name]
        else:
            pattern = re.compile(
                r"(?<![\w$.])" + re.escape(name) + r"\s*=\s*\{"
            )
            matches = list(pattern.finditer(self.s, 0, before))
            if not matches:
                raise ValueError(f"definition not found: {name}")
            start = matches[-1].end() - 1
            parser = _JsLiteralParser(self.s, start, self.defs)
            value = parser.parse_object()
            self.defs[name] = value
        for prop in chain[1:]:
            if not isinstance(value, dict) or prop not in value:
                raise ValueError(f"missing spread property: {chain}")
            value = value[prop]
        if not isinstance(value, dict):
            raise ValueError(f"spread is not an object: {chain}")
        return value

    def parse_object(self) -> dict:
        self._skip_ws()
        if self.s[self.i : self.i + 1] != "{":
            raise ValueError(f"object expected at {self.i}")
        self.i += 1
        out: dict = {}
        while True:
            self._skip_ws()
            if self.s[self.i : self.i + 1] == "}":
                self.i += 1
                return out
            if self.s.startswith("...", self.i):
                self.i += 3
                self._skip_ws()
                before = self.i
                chain = [self._read_ident()]
                while self.i < len(self.s) and self.s[self.i] == ".":
                    self.i += 1
                    chain.append(self._read_ident())
                out.update(self._resolve_chain(chain, before))
            else:
                if self.s[self.i] in "\"'`":
                    key = self._read_string()
                else:
                    key = self._read_ident()
                self._skip_ws()
                if self.s[self.i : self.i + 1] != ":":
                    raise ValueError(f"':' expected at {self.i}")
                self.i += 1
                self._skip_ws()
                kind = self.s[self.i : self.i + 1]
                if kind in "\"'`":
                    out[key] = self._read_string()
                elif kind == "{":
                    out[key] = self.parse_object()
                else:
                    raise ValueError(f"unsupported value at {self.i} for {key}")
            self._skip_ws()
            char = self.s[self.i : self.i + 1]
            if char == ",":
                self.i += 1
                continue
            if char == "}":
                self.i += 1
                return out
            raise ValueError(f"',' or '}}' expected at {self.i}")


def _flatten_en(node: dict, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    for key, value in node.items():
        full = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            flat.update(_flatten_en(value, full))
        elif isinstance(value, str):
            flat[full] = value
    return flat


def load_en_dictionary(bundle: Path | None = None) -> dict[str, str]:
    """Extract the app's embedded English source strings from the i18n bundle."""
    path = bundle or find_bundle(I18N_MARKERS)
    text = path.read_text(encoding="utf-8", errors="ignore")
    markers = (
        r'\{\s*"common\.language\.russian"\s*:\s*"Russian"\s*,',
        r'\{\s*"common\.loading"\s*:\s*"Loading\.\.\."\s*,',
    )
    best: dict[str, str] = {}
    tried: set[int] = set()
    for marker in markers:
        for match in re.finditer(marker, text):
            start = match.start()
            if start in tried:
                continue
            tried.add(start)
            try:
                raw = _JsLiteralParser(text, start, {}).parse_object()
            except (ValueError, KeyError, IndexError):
                continue
            flat = _flatten_en(raw)
            if "common.language.english" in flat and len(flat) > 500:
                return flat
            if len(flat) > len(best):
                best = flat
    return best


def _protect(value: str) -> tuple[str, list[str]]:
    """Hide placeholders, inline code and tags before sending text to translate."""
    tokens: list[str] = []

    def replace(match: re.Match[str]) -> str:
        tokens.append(match.group(0))
        return f"OCVRT{len(tokens) - 1}END"

    return PLACEHOLDER_RE.sub(replace, value.replace("\n", "OCNEWLINEEND")), tokens


def _restore(value: str, tokens: list[str]) -> str:
    """Put protected fragments back after translation."""
    value = value.replace("OCNEWLINEEND", "\n")
    for index, token in enumerate(tokens):
        value = re.sub(rf"OCVRT{index}END", lambda _: token, value, flags=re.IGNORECASE)
    return value


def _fallback(value: str) -> str:
    """Apply the offline substitution table to a Ukrainian string."""
    substitutions = sorted(UK_TO_RU.items(), key=lambda item: len(item[0]), reverse=True)
    for old, new in substitutions:
        value = value.replace(old, new)
    return value


def _load_cache() -> dict[str, str]:
    """Read cached Ukrainian -> Russian translations."""
    if not TRANSLATION_CACHE.exists():
        return {}
    try:
        data = json.loads(TRANSLATION_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_cache(cache: dict[str, str]) -> None:
    """Persist translations so later runs work without network access."""
    body = json.dumps(cache, ensure_ascii=False, indent=0, sort_keys=True)
    TRANSLATION_CACHE.write_text(body + "\n", encoding="utf-8")


def _load_json_dict(path: Path) -> dict:
    """Read a JSON object, returning an empty dict when absent or broken."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_ai_overrides() -> dict[str, str]:
    """Read verified Russian corrections produced by the AI second pass."""
    return {
        str(key): value
        for key, value in _load_json_dict(AI_OVERRIDES_FILE).items()
        if isinstance(value, str) and value
    }


class _ProviderError(RuntimeError):
    """One translation provider failed for the current string."""

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        cooldown: float = 0.0,
        exhausted: bool = False,
    ):
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.cooldown = cooldown
        self.exhausted = exhausted


_provider_lock = threading.Lock()
_provider_list: list[dict] | None = None
_provider_ledger: dict[str, dict] | None = None


def _provider_day() -> str:
    return datetime.now().astimezone().date().isoformat()


def _load_provider_ledger_locked() -> dict[str, dict]:
    global _provider_ledger
    if _provider_ledger is not None:
        return _provider_ledger
    ledger: dict[str, dict] = {}
    for name, entry in _load_json_dict(TRANSLATE_LEDGER).items():
        if not isinstance(entry, dict):
            continue
        try:
            cooldown_until = float(entry.get("cooldown_until") or 0)
        except (TypeError, ValueError):
            cooldown_until = 0.0
        try:
            used_today = int(entry.get("used_today") or 0)
        except (TypeError, ValueError):
            used_today = 0
        ledger[str(name)] = {
            "cooldown_until": cooldown_until,
            "used_today": used_today,
            "day": str(entry.get("day") or ""),
            "exhausted": bool(entry.get("exhausted")),
        }
    _provider_ledger = ledger
    return ledger


def _write_provider_ledger_locked() -> None:
    try:
        TRANSLATE_LEDGER.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps(_provider_ledger or {}, ensure_ascii=False, indent=2, sort_keys=True)
        TRANSLATE_LEDGER.write_text(body + "\n", encoding="utf-8")
    except OSError:
        pass


def _load_deepl_key() -> str:
    """Read the DeepL key from env or private (gitignored) local configs."""
    key = os.environ.get("RU_DEEPL_API_KEY", "").strip()
    if key:
        return key
    for path in (TRANSLATE_LOCAL_CONFIG, EXT_LOCALE_SECRET):
        data = _load_json_dict(path)
        for field in ("deepl_auth_key", "deeplKey", "deepl_api_key", "deepl"):
            raw = data.get(field)
            if isinstance(raw, dict):
                raw = raw.get("auth_key") or raw.get("key") or raw.get("apiKey")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return ""


def _get_providers() -> list[dict]:
    global _provider_list
    with _provider_lock:
        if _provider_list is not None:
            return list(_provider_list)
        providers: list[dict] = []
        if os.environ.get("RU_DEEPL_DISABLE", "") != "1":
            key = _load_deepl_key()
            if key:
                providers.append({"name": "deepl", "key": key})
        providers.append({"name": "google"})
        _provider_list = providers
        return list(providers)


def _provider_char_cap(name: str) -> int:
    raw = os.environ.get("RU_DEEPL_DAILY_CHARS" if name == "deepl" else "RU_GOOGLE_DAILY_CHARS", "")
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def _provider_ready(provider: dict, chars: int) -> bool:
    """Whether a provider is off cooldown and under its optional daily cap."""
    name = provider["name"]
    now = time.time()
    with _provider_lock:
        ledger = _load_provider_ledger_locked()
        entry = ledger.setdefault(
            name,
            {"cooldown_until": 0.0, "used_today": 0, "day": "", "exhausted": False},
        )
        day = _provider_day()
        changed = False
        if entry["day"] != day:
            entry["day"] = day
            entry["used_today"] = 0
            entry["exhausted"] = False
            changed = True
        ready = not entry["exhausted"] and entry["cooldown_until"] <= now
        cap = _provider_char_cap(name)
        if ready and cap and entry["used_today"] + chars > cap:
            ready = False
        if changed:
            _write_provider_ledger_locked()
        return ready


def _provider_succeeded(name: str, chars: int) -> None:
    with _provider_lock:
        ledger = _load_provider_ledger_locked()
        entry = ledger.setdefault(
            name,
            {"cooldown_until": 0.0, "used_today": 0, "day": "", "exhausted": False},
        )
        day = _provider_day()
        if entry["day"] != day:
            entry["day"] = day
            entry["used_today"] = 0
        entry["used_today"] += chars
        _write_provider_ledger_locked()


def _provider_failed(provider: dict, error: _ProviderError) -> None:
    """Apply cooldown or permanent exhaustion so other workers rotate away."""
    name = provider["name"]
    with _provider_lock:
        ledger = _load_provider_ledger_locked()
        entry = ledger.setdefault(
            name,
            {"cooldown_until": 0.0, "used_today": 0, "day": "", "exhausted": False},
        )
        if error.exhausted:
            entry["exhausted"] = True
        if error.cooldown > 0:
            entry["cooldown_until"] = max(entry["cooldown_until"], time.time() + error.cooldown)
        _write_provider_ledger_locked()


def _translate_with_deepl(protected: str, key: str, source: str, target: str) -> str:
    source_lang = {"uk": "UK", "en": "EN"}.get(source, source.upper())
    target_lang = target.upper()
    body = urllib.parse.urlencode(
        {"text": protected, "source_lang": source_lang, "target_lang": target_lang}
    ).encode("utf-8")
    headers = {
        "Authorization": f"DeepL-Auth-Key {key}",
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Mozilla/5.0",
    }
    last = "no endpoint"
    for index, url in enumerate(DEEPL_URLS):
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.load(response)
            return payload["translations"][0]["text"]
        except urllib.error.HTTPError as exc:
            code = exc.code
            last = f"HTTP {code}"
            if code == 456:
                raise _ProviderError("deepl", "quota exceeded (HTTP 456)", exhausted=True) from exc
            if code == 429:
                raise _ProviderError("deepl", "rate limited (HTTP 429)", cooldown=900) from exc
            if code in (401, 403, 404) and index + 1 < len(DEEPL_URLS):
                continue
            if code in (401, 403, 404):
                raise _ProviderError("deepl", f"auth/endpoint error (HTTP {code})", cooldown=21600) from exc
            if 500 <= code < 600:
                raise _ProviderError("deepl", last, cooldown=60) from exc
            raise _ProviderError("deepl", last, cooldown=120) from exc
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise _ProviderError("deepl", type(exc).__name__, cooldown=60) from exc
    raise _ProviderError("deepl", last, cooldown=120)


def _translate_with_google(protected: str, source: str, target: str) -> str:
    last = "unreachable"
    for client in TRANSLATE_CLIENTS:
        url = TRANSLATE_URL + "?" + urllib.parse.urlencode(
            {"client": client, "sl": source, "tl": target, "dt": "t", "q": protected}
        )
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.load(response)
            return "".join(segment[0] for segment in payload[0])
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code == 429:
                raise _ProviderError("google", "rate limited (HTTP 429)", cooldown=900) from exc
        except (OSError, ValueError, IndexError, KeyError, TypeError) as exc:
            last = type(exc).__name__
    cooldown = 120 if last.startswith("HTTP 5") or last == "HTTP 403" else 60
    raise _ProviderError("google", last, cooldown=cooldown)


def _translate_one(value: str, source: str = "uk", target: str = "ru") -> str:
    """Translate one string through the provider queue (DeepL, then Google)."""
    protected, tokens = _protect(value)
    errors: list[str] = []
    for provider in _get_providers():
        name = provider["name"]
        if not _provider_ready(provider, len(value)):
            continue
        try:
            if name == "deepl":
                translated = _translate_with_deepl(protected, provider["key"], source, target)
            else:
                translated = _translate_with_google(protected, source, target)
            _provider_succeeded(name, len(value))
            return _restore(translated, tokens)
        except _ProviderError as exc:
            _provider_failed(provider, exc)
            errors.append(str(exc))
    detail = "; ".join(errors[-3:]) if errors else "no provider available (cooldown/exhausted)"
    raise RuntimeError(f"translation failed {source}->{target}: {detail}")


def expand_from_ukrainian(allow_network: bool = False) -> dict[str, str]:
    """Build Russian strings from the Ukrainian locale, using cached translations."""
    uk = load_uk_dictionary()
    if not uk:
        return {}

    cache = _load_cache()
    pending = _pending_values(uk, cache)

    if pending and allow_network:
        total = len(pending)
        print(f"translating {total} new strings with {TRANSLATE_WORKERS} workers", flush=True)
        done = 0
        failures = 0
        stopped = False
        with ThreadPoolExecutor(max_workers=TRANSLATE_WORKERS) as pool:
            futures = {pool.submit(_translate_one, value): value for value in pending}
            for future in as_completed(futures):
                if stopped:
                    future.cancel()
                    continue
                original = futures[future]
                try:
                    cache[original] = future.result()
                    failures = 0
                    done += 1
                    if done % 100 == 0:
                        _save_cache(cache)
                        print(f"translated {done}/{total}", flush=True)
                except (OSError, ValueError, RuntimeError) as exc:
                    failures += 1
                    if failures == 1:
                        print(f"translation failed: {exc}", file=sys.stderr)
                    if failures >= MAX_TRANSLATE_FAILURES:
                        print(
                            f"provider queue unavailable after {done} translations, stopping",
                            file=sys.stderr,
                        )
                        stopped = True
                        for pending_future in futures:
                            pending_future.cancel()
        _save_cache(cache)

    result = {}
    for key, value in uk.items():
        if value in cache:
            result[key] = cache[value]
        elif not CYRILLIC_RE.search(value):
            result[key] = value
    return result


def all_strings(allow_network: bool = False) -> dict[str, str]:
    """Return the automatic broad dictionary with verified and manual overrides."""
    return {
        **expand_from_ukrainian(allow_network),
        **_load_ai_overrides(),
        **RU,
    }


def uncovered_samples(
    uk: dict[str, str], cache: dict[str, str], limit: int = 40
) -> list[str]:
    """First ``limit`` uk entries whose Russian translation is missing.

    These are exactly the UI strings that fall back to English after the
    patch: a new OpenChamber version adds uk entries (e.g. new settings
    items), and until their uk->ru translation is cached they never reach
    the ru dictionary.
    """
    out: list[str] = []
    for key, value in uk.items():
        if CYRILLIC_RE.search(value) and value not in cache:
            out.append(f"{key} = {value[:60]}")
            if len(out) >= limit:
                break
    return out


def _pending_values(uk: dict[str, str], cache: dict[str, str]) -> list[str]:
    """Distinct Cyrillic uk values without a cached ru translation."""
    return [
        value
        for value in dict.fromkeys(uk.values())
        if CYRILLIC_RE.search(value) and value not in cache
    ]


def _load_en_cache() -> dict[str, str]:
    return {
        str(key): value
        for key, value in _load_json_dict(EN_TRANSLATION_CACHE).items()
        if isinstance(value, str)
    }


def _save_en_cache(cache: dict[str, str]) -> None:
    EN_TRANSLATION_CACHE.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(cache, ensure_ascii=False, indent=0, sort_keys=True)
    EN_TRANSLATION_CACHE.write_text(body + "\n", encoding="utf-8")


def _load_verification() -> dict:
    data = _load_json_dict(VERIFICATION_FILE)
    checked = data.get("checked") if isinstance(data.get("checked"), dict) else {}
    pending = data.get("pendingReview") if isinstance(data.get("pendingReview"), dict) else {}
    return {"checked": checked, "pendingReview": pending}


def _save_verification(verification: dict) -> None:
    VERIFICATION_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(verification, ensure_ascii=False, indent=2, sort_keys=True)
    VERIFICATION_FILE.write_text(body + "\n", encoding="utf-8")


def _save_ai_overrides(overrides: dict[str, str]) -> None:
    AI_OVERRIDES_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(overrides, ensure_ascii=False, indent=2, sort_keys=True)
    AI_OVERRIDES_FILE.write_text(body + "\n", encoding="utf-8")


def _verification_signature(en_text: str, uk_text: str, ru_text: str, en_ru: str) -> str:
    raw = "\x1f".join((en_text, uk_text, ru_text, en_ru)).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value.strip()).casefold().replace("ё", "е")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _mark_review(verification: dict, key: str, item: dict, reason: str) -> None:
    verification["checked"].pop(key, None)
    verification["pendingReview"][key] = {
        "en": item.get("en", ""),
        "uk": item.get("uk", ""),
        "ru": item.get("current", ""),
        "candidate": item.get("candidate", ""),
        "reason": reason[:500],
        "at": _now_iso(),
    }


def _record_checked(
    verification: dict,
    key: str,
    item: dict,
    *,
    verdict: str,
    translation: str,
    reason: str,
    judge: str,
    signature: str,
) -> None:
    verification["pendingReview"].pop(key, None)
    verification["checked"][key] = {
        "en": item.get("en", ""),
        "uk": item.get("uk", ""),
        "ru": translation,
        "enRu": item.get("candidate", ""),
        "verdict": verdict,
        "reason": reason[:500],
        "judge": judge,
        "at": _now_iso(),
        "sig": signature,
    }


class _JudgeTransportError(Exception):
    def __init__(self, message: str, *, transient: bool):
        super().__init__(message)
        self.transient = transient


class _JudgeFormatError(Exception):
    pass


_JUDGE_SYSTEM_PROMPT = (
    "You review UI localization from English into Russian. For each item compare "
    "the English source, the Ukrainian source, the current Russian translation, "
    "and a candidate Russian translation produced from the English source. Decide "
    "which Russian text correctly conveys the English meaning in natural UI Russian. "
    "The current text is wrong when it has a different meaning (false friend, wrong "
    "sense, mistranslation). If both are wrong, rewrite the Russian text. Preserve "
    "placeholders such as {count}, ${name}, %s, <tags>, backticks and code tokens "
    "exactly. Reply with strict JSON only, no markdown and no prose."
)

_JUDGE_LAST_ERROR: dict[str, str] = {}
_judge_lock = threading.Lock()
_judge_down: dict[str, float] = {}


def _judge_endpoint_ready(name: str) -> bool:
    with _judge_lock:
        return time.time() >= _judge_down.get(name, 0.0)


def _judge_endpoint_fail(name: str, reason: str, cooldown: float) -> None:
    with _judge_lock:
        _judge_down[name] = time.time() + cooldown
        _JUDGE_LAST_ERROR[name] = reason


def _read_omniroute_credentials() -> tuple[str, str]:
    key = os.environ.get("RU_JUDGE_OMNIROUTE_KEY", "").strip()
    if not key:
        key = os.environ.get("OMNIROUTE_API_KEY", "").strip()
    base = os.environ.get("RU_JUDGE_OMNIROUTE_URL", "").strip()
    if key and base:
        return key, base.rstrip("/")
    config = _load_json_dict(OMNIROUTE_CONFIG)
    providers = config.get("providers")
    if not isinstance(providers, dict):
        providers = config.get("provider") if isinstance(config.get("provider"), dict) else {}
    entry = providers.get("omniroute") if isinstance(providers, dict) else None
    if isinstance(entry, dict):
        settings = entry.get("settings") or entry.get("options") or {}
        if isinstance(settings, dict):
            key = key or str(settings.get("apiKey") or "").strip()
            base = base or str(settings.get("baseURL") or "").strip()
    return key, base.rstrip("/")


_local_judge_model_cache: dict[str, str] = {}


def _local_judge_model(base: str) -> str:
    if base in _local_judge_model_cache:
        return _local_judge_model_cache[base]
    try:
        with urllib.request.urlopen(base + "/models", timeout=3) as response:
            payload = json.load(response)
        ids = [
            str(entry.get("id"))
            for entry in payload.get("data", [])
            if isinstance(entry, dict) and entry.get("id")
        ]
    except (OSError, ValueError, IndexError, TypeError, AttributeError):
        ids = []
    model = ""
    for candidate in ids:
        if "iq2_xs" in candidate and not any(
            token in candidate for token in ("128k", "240k", "dflash", "overflow")
        ):
            model = candidate
            break
    if not model and ids:
        model = ids[0]
    _local_judge_model_cache[base] = model
    return model


def _judge_endpoints() -> list[dict]:
    """Build OmniRoute free-model endpoints and the local PolyStrata fallback."""
    endpoints: list[dict] = []
    if os.environ.get("RU_JUDGE_OMNIROUTE_DISABLE", "") != "1":
        key, base = _read_omniroute_credentials()
        if key and base:
            models = [
                item.strip()
                for item in os.environ.get(
                    "RU_JUDGE_MODELS", "auto/best-free,auto/coding:free"
                ).split(",")
                if item.strip()
            ]
            try:
                timeout = float(os.environ.get("RU_JUDGE_OMNIROUTE_TIMEOUT", "90"))
            except ValueError:
                timeout = 90.0
            for model in models:
                endpoints.append(
                    {
                        "name": f"omniroute:{model}",
                        "url": base + "/chat/completions",
                        "key": key,
                        "model": model,
                        "timeout": timeout,
                        "max_tokens": 2048,
                    }
                )
    if os.environ.get("RU_JUDGE_LOCAL_DISABLE", "") != "1":
        local_base = os.environ.get(
            "RU_JUDGE_LOCAL_URL", "http://127.0.0.1:8080/v1"
        ).rstrip("/")
        local_model = os.environ.get("RU_JUDGE_LOCAL_MODEL", "").strip()
        if not local_model:
            local_model = _local_judge_model(local_base)
        if local_model:
            try:
                timeout = float(os.environ.get("RU_JUDGE_LOCAL_TIMEOUT", "300"))
            except ValueError:
                timeout = 300.0
            endpoints.append(
                {
                    "name": f"local:{local_model}",
                    "url": local_base + "/chat/completions",
                    "key": os.environ.get("RU_JUDGE_LOCAL_KEY", "").strip(),
                    "model": local_model,
                    "timeout": timeout,
                    "max_tokens": 4096,
                }
            )
    return endpoints


def _post_judge(endpoint: dict, messages: list[dict]) -> str:
    """Send one chat completion request and return message content."""
    body = {
        "model": endpoint["model"],
        "messages": messages,
        "temperature": 0,
        "max_tokens": endpoint.get("max_tokens", 2048),
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "openchamber-ru-verify",
    }
    if endpoint.get("key"):
        headers["Authorization"] = "Bearer " + endpoint["key"]
    request = urllib.request.Request(
        endpoint["url"],
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=endpoint.get("timeout", 90)) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as exc:
        transient = exc.code == 429 or 500 <= exc.code < 600
        raise _JudgeTransportError(
            f"HTTP {exc.code}", transient=transient
        ) from exc
    except (OSError, ValueError, TimeoutError) as exc:
        raise _JudgeTransportError(type(exc).__name__, transient=True) from exc
    try:
        message = payload["choices"][0]["message"]
        content = message.get("content") or ""
        if isinstance(content, list):
            content = "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise ValueError("empty content")
        return content
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as exc:
        raise _JudgeFormatError(f"unexpected response shape: {type(exc).__name__}") from exc


def _decode_judge_json(content: str):
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[\w-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(text, index)
        except ValueError:
            continue
        if isinstance(value, (dict, list)):
            return value
    raise _JudgeFormatError("response is not JSON")


def _decision_from_raw(raw: object, item: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    current = item["current"]
    candidate = item["candidate"]
    choice_raw = str(raw.get("choice") or "").strip().lower()
    translation_raw = raw.get("translation")
    translation = (
        translation_raw.strip() if isinstance(translation_raw, str) else ""
    )
    if choice_raw.startswith("current") or choice_raw in ("keep", "original", "existing"):
        choice = "current"
    elif choice_raw.startswith("candidate") or choice_raw in ("en", "english"):
        choice = "candidate"
    elif choice_raw.startswith("rewrite") or choice_raw in (
        "fix",
        "correct",
        "corrected",
        "new",
        "other",
    ):
        choice = "rewrite"
    else:
        choice = ""
    if not translation:
        if choice == "current":
            translation = current
        elif choice == "candidate":
            translation = candidate
        else:
            return None
    reason_raw = raw.get("reason")
    return {
        "choice": choice or "rewrite",
        "translation": translation,
        "reason": str(reason_raw or "")[:300],
    }


def _valid_judge_translation(item: dict, translation: str) -> bool:
    if not isinstance(translation, str) or not translation.strip():
        return False
    current = item["current"]
    candidate = item["candidate"]
    if len(translation) > max(400, 8 * max(len(item.get("en", "")), len(current), len(candidate))):
        return False
    if (CYRILLIC_RE.search(current) or CYRILLIC_RE.search(candidate)) and not CYRILLIC_RE.search(translation):
        return False
    final_tokens = PLACEHOLDER_RE.findall(translation)
    for source in (current, candidate):
        for token in set(PLACEHOLDER_RE.findall(source)):
            if final_tokens.count(token) < PLACEHOLDER_RE.findall(source).count(token):
                return False
    return True


def _parse_batch_decisions(raw: object, items: list[dict]) -> dict[str, dict]:
    """Map a judge response onto item keys; ignore invalid entries."""
    entries: list[tuple[object, object]] = []
    if isinstance(raw, list):
        entries = [(index, value) for index, value in enumerate(raw)]
    elif isinstance(raw, dict):
        for field in ("results", "items", "decisions", "translations"):
            if isinstance(raw.get(field), list):
                entries = [(index, value) for index, value in enumerate(raw[field])]
                break
        if not entries:
            if len(items) == 1 and ("choice" in raw or "translation" in raw):
                entries = [(0, raw)]
            else:
                for index, item in enumerate(items):
                    key = item["key"]
                    if key in raw:
                        entries.append((index, raw[key]))
                    elif str(index + 1) in raw:
                        entries.append((index, raw[str(index + 1)]))
                    elif str(index) in raw:
                        entries.append((index, raw[str(index)]))
        if not entries and any(str(i + 1) in raw for i in range(len(items))):
            entries = [(i, raw[str(i + 1)]) for i in range(len(items)) if str(i + 1) in raw]
    by_index = {index: item for index, item in enumerate(items)}
    by_key = {item["key"]: item for item in items}
    decisions: dict[str, dict] = {}
    for default_index, entry in entries:
        if not isinstance(entry, dict):
            continue
        item = None
        if entry.get("key") in by_key:
            item = by_key[str(entry["key"])]
        elif isinstance(entry.get("index"), int) and 1 <= entry["index"] <= len(items):
            item = items[entry["index"] - 1]
        elif isinstance(default_index, int) and 0 <= default_index < len(items):
            item = items[default_index]
        if item is None:
            continue
        decision = _decision_from_raw(entry, item)
        if decision is None or not _valid_judge_translation(item, decision["translation"]):
            continue
        decisions[item["key"]] = decision
    return decisions


def _request_judge(
    items: list[dict], endpoints: list[dict]
) -> tuple[dict[str, dict], list[str], list[str]]:
    """Try judge endpoints for a batch; return decisions, used names, errors."""
    prompt_items = [
        {
            "index": index + 1,
            "key": item["key"],
            "en": item["en"],
            "uk": item["uk"],
            "current": item["current"],
            "candidate": item["candidate"],
        }
        for index, item in enumerate(items)
    ]
    prompt = (
        "Items (JSON array): "
        + json.dumps(prompt_items, ensure_ascii=False, separators=(",", ":"))
        + "\nReturn a JSON array of objects, one per item in the same order: "
        '[{"index":1,"choice":"current"|"candidate"|"rewrite",'
        '"translation":"final Russian text","reason":"short reason"}]. '
        "No prose, no markdown."
    )
    messages = [
        {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    decisions: dict[str, dict] = {}
    used: list[str] = []
    errors: list[str] = []
    for endpoint in endpoints:
        if not _judge_endpoint_ready(endpoint["name"]):
            continue
        try:
            content = _post_judge(endpoint, messages)
        except _JudgeTransportError as exc:
            errors.append(f"{endpoint['name']}: {exc}")
            _judge_endpoint_fail(
                endpoint["name"],
                str(exc),
                60 if exc.transient else 3600,
            )
            continue
        except _JudgeFormatError as exc:
            errors.append(f"{endpoint['name']}: {exc}")
            _judge_endpoint_fail(endpoint["name"], str(exc), 120)
            continue
        try:
            parsed = _parse_batch_decisions(_decode_judge_json(content), items)
        except _JudgeFormatError as exc:
            errors.append(f"{endpoint['name']}: {exc}")
            _judge_endpoint_fail(endpoint["name"], str(exc), 120)
            continue
        if not parsed:
            errors.append(f"{endpoint['name']}: no valid decisions")
            _judge_endpoint_fail(endpoint["name"], "no valid decisions", 60)
            continue
        decisions.update({k: v for k, v in parsed.items() if k not in decisions})
        if endpoint["name"] not in used:
            used.append(endpoint["name"])
        if len(decisions) == len(items):
            break
    return decisions, used, errors


def _judge_items(
    items: list[dict], endpoints: list[dict], errors: list[str]
) -> tuple[dict[str, dict], list[str]]:
    """Resolve a batch with retry/splitting when only part of it parsed."""
    decisions, used, batch_errors = _request_judge(items, endpoints)
    errors.extend(batch_errors)
    missing = [item for item in items if item["key"] not in decisions]
    if missing and len(items) > 1 and any(
        _judge_endpoint_ready(endpoint["name"]) for endpoint in endpoints
    ):
        middle = max(1, len(missing) // 2)
        for part in (missing[:middle], missing[middle:]):
            if not part:
                continue
            sub_decisions, sub_used = _judge_items(part, endpoints, errors)
            decisions.update(sub_decisions)
            for name in sub_used:
                if name not in used:
                    used.append(name)
    return decisions, used


def _judge_unavailable_reason(endpoints: list[dict], errors: list[str]) -> str:
    if not endpoints:
        return (
            "AI judge unavailable: no judge endpoint configured or enabled "
            "(OmniRoute key missing, local PolyStrata model not found, or disabled)"
        )
    detail = errors[:]
    for endpoint in endpoints:
        if not detail:
            detail.append(
                f"{endpoint['name']}: {_JUDGE_LAST_ERROR.get(endpoint['name'], 'cooldown')}"
            )
    joined = "; ".join(detail[:3])
    return f"AI judge unavailable: {joined}"[:480]


def _translate_english_values(
    values: list[str], en_cache: dict[str, str], allow_network: bool
) -> tuple[int, int]:
    """Translate missing English source strings to Russian for comparison."""
    missing = [value for value in dict.fromkeys(values) if value not in en_cache]
    if not missing or not allow_network:
        return 0, 0
    added = 0
    failures = 0
    stopped = False
    with ThreadPoolExecutor(max_workers=TRANSLATE_WORKERS) as pool:
        futures = {
            pool.submit(_translate_one, value, "en", "ru"): value for value in missing
        }
        for future in as_completed(futures):
            if stopped:
                future.cancel()
                continue
            original = futures[future]
            try:
                translated = future.result()
                if translated and translated.strip():
                    en_cache[original] = translated
                    added += 1
                failures += 1 if not translated or not translated.strip() else 0
                if added % 100 == 0 and added:
                    _save_en_cache(en_cache)
            except (OSError, ValueError, RuntimeError):
                failures += 1
                if failures >= MAX_TRANSLATE_FAILURES:
                    stopped = True
                    for pending in futures:
                        pending.cancel()
    if added:
        _save_en_cache(en_cache)
    return added, failures


def verify_translations(
    allow_network: bool = False,
    keys: list[str] | None = None,
    limit: int | None = None,
    allow_judge: bool = True,
) -> dict:
    """Second pass: compare ru against the English meaning and judge disputes."""
    uk = load_uk_dictionary()
    en = load_en_dictionary()
    report: dict = {
        "candidates": 0,
        "alreadyChecked": 0,
        "equal": 0,
        "disputes": 0,
        "keptByJudge": 0,
        "correctedByJudge": 0,
        "manualReview": 0,
        "pendingReviewTotal": 0,
        "enTranslated": 0,
        "enTranslationFailures": 0,
        "skippedMissingEnglishTranslation": 0,
        "unknownKeys": [],
        "judgeEndpoints": [],
        "errors": [],
    }
    if not uk:
        report["errors"].append("Ukrainian source dictionary not found")
        return report
    if not en:
        report["errors"].append("English source dictionary not found in i18n bundle")
        return report

    cache = _load_cache()
    overrides = _load_ai_overrides()
    en_cache = _load_en_cache()
    verification = _load_verification()
    if keys:
        requested = [str(key).strip() for key in keys if str(key).strip()]
        report["unknownKeys"] = [key for key in requested if key not in uk]
        candidate_keys = [key for key in requested if key in uk]
    else:
        candidate_keys = sorted(uk)

    items: list[dict] = []
    for key in candidate_keys:
        uk_text = uk.get(key)
        if uk_text is None:
            continue
        current = RU.get(key)
        if current is None:
            current = overrides.get(key)
        if current is None:
            current = cache.get(uk_text)
        if not isinstance(current, str) or not current:
            continue
        if key not in RU and key not in overrides and not CYRILLIC_RE.search(uk_text):
            # Untranslated English fallback passed through unchanged; nothing to verify.
            continue
        items.append(
            {
                "key": key,
                "en": en.get(key),
                "uk": uk_text,
                "current": current,
                "candidate": "",
            }
        )
    if limit is not None and limit >= 0:
        items = items[:limit]
    report["candidates"] = len(items)

    missing_en_source = [item for item in items if not item.get("en")]
    for item in missing_en_source:
        _mark_review(
            verification,
            item["key"],
            item,
            "English source string is missing for this key",
        )
        report["manualReview"] += 1
    work_items = [
        item
        for item in items
        if item.get("en") and item["key"] not in {m["key"] for m in missing_en_source}
    ]

    en_added, en_failed = _translate_english_values(
        [item["en"] for item in work_items], en_cache, allow_network
    )
    report["enTranslated"] = en_added
    report["enTranslationFailures"] = en_failed

    disputes: list[dict] = []
    saved_counter = 0
    translation_failed_keys: set[str] = set()
    for item in work_items:
        key = item["key"]
        en_ru = en_cache.get(item["en"])
        if not en_ru:
            if allow_network and en_failed:
                translation_failed_keys.add(key)
                _mark_review(
                    verification,
                    key,
                    item,
                    "English->Russian candidate translation failed (provider unavailable)",
                )
                report["manualReview"] += 1
            else:
                report["skippedMissingEnglishTranslation"] += 1
            continue
        item["candidate"] = en_ru
        signature = _verification_signature(
            item["en"], item["uk"], item["current"], en_ru
        )
        previous = verification["checked"].get(key)
        if (
            isinstance(previous, dict)
            and previous.get("sig") == signature
            and key not in verification["pendingReview"]
        ):
            report["alreadyChecked"] += 1
            continue
        if _normalize_text(item["current"]) == _normalize_text(en_ru):
            _record_checked(
                verification,
                key,
                item,
                verdict="equal",
                translation=item["current"],
                reason="current translation matches English->Russian candidate",
                judge="compare",
                signature=signature,
            )
            report["equal"] += 1
            saved_counter += 1
            if saved_counter % 100 == 0:
                _save_verification(verification)
            continue
        item["sig"] = signature
        disputes.append(item)
    report["disputes"] = len(disputes)

    if disputes:
        endpoints = _judge_endpoints() if allow_judge else []
        report["judgeEndpoints"] = [endpoint["name"] for endpoint in endpoints]
        judge_errors: list[str] = []
        batch_size = 8
        judges_used: list[str] = []
        for start in range(0, len(disputes), batch_size):
            batch = disputes[start : start + batch_size]
            decisions, used = _judge_items(batch, endpoints, judge_errors)
            for name in used:
                if name not in judges_used:
                    judges_used.append(name)
            for item in batch:
                key = item["key"]
                decision = decisions.get(key)
                if decision is None:
                    reason = (
                        "AI judge skipped (offline mode)"
                        if not allow_judge
                        else _judge_unavailable_reason(endpoints, judge_errors)
                    )
                    _mark_review(verification, key, item, reason)
                    report["manualReview"] += 1
                    continue
                final = decision["translation"]
                judge_name = ", ".join(judges_used[-1:]) or "judge"
                if _normalize_text(final) == _normalize_text(item["current"]):
                    _record_checked(
                        verification,
                        key,
                        item,
                        verdict="kept",
                        translation=item["current"],
                        reason=decision.get("reason", ""),
                        judge=judge_name,
                        signature=item["sig"],
                    )
                    report["keptByJudge"] += 1
                elif key in RU:
                    _mark_review(
                        verification,
                        key,
                        item,
                        f"AI judge suggested '{final}': {decision.get('reason', '')}",
                    )
                    report["manualReview"] += 1
                else:
                    overrides[key] = final
                    _record_checked(
                        verification,
                        key,
                        item,
                        verdict="corrected",
                        translation=final,
                        reason=decision.get("reason", ""),
                        judge=judge_name,
                        signature=item["sig"],
                    )
                    report["correctedByJudge"] += 1
                    _save_ai_overrides(overrides)
            _save_verification(verification)
        report["errors"] = judge_errors[:5]
        _save_verification(verification)

    _save_en_cache(en_cache)
    _save_verification(verification)
    report["pendingReviewTotal"] = len(verification["pendingReview"])
    report["pendingReviewSample"] = [
        f"{key}: {str(entry.get('reason', ''))[:120]}"
        for key, entry in list(verification["pendingReview"].items())[:5]
        if isinstance(entry, dict)
    ]
    if translation_failed_keys:
        report["errors"] = report["errors"] or [
            f"en->ru candidate translation failed for {len(translation_failed_keys)} key(s)"
        ]
    return report


def print_verify_report(report: dict, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
        return
    if report.get("errors") and report.get("candidates", 0) == 0:
        for error in report["errors"]:
            print(f"error: {error}")
        return
    print(f"candidates: {report['candidates']}")
    print(f"already checked: {report['alreadyChecked']}")
    print(f"equal to English->Russian candidate: {report['equal']}")
    print(f"disputes: {report['disputes']}")
    print(f"kept by AI judge: {report['keptByJudge']}")
    print(f"corrected by AI judge: {report['correctedByJudge']}")
    print(f"marked for manual review: {report['manualReview']}")
    print(f"pending review total: {report['pendingReviewTotal']}")
    print(f"en->ru translated this run: {report['enTranslated']}")
    print(f"en->ru translation failures: {report['enTranslationFailures']}")
    if report.get("skippedMissingEnglishTranslation"):
        print(
            "skipped without en->ru candidate: "
            f"{report['skippedMissingEnglishTranslation']}"
        )
    if report.get("unknownKeys"):
        print(f"unknown keys: {', '.join(report['unknownKeys'])}")
    if report.get("judgeEndpoints"):
        print(f"judge endpoints: {', '.join(report['judgeEndpoints'])}")
    for error in report.get("errors", [])[:5]:
        print(f"  judge note: {error}")
    for sample in report.get("pendingReviewSample", []):
        print(f"  review: {sample}")



# (sentinel of an already patched build, pattern, replacement). The regexes
# deliberately capture minified identifiers instead of naming them, so a new
# stable/canary bundle does not require editing this file again.
MAIN_REPLACEMENTS = (
    # Insert ``ru`` next to ``en`` in the UI locale list. The list's quote
    # style (double vs backtick) changed between build generations.
    (
        ('"en","ru","de"', "`en`,`ru`"),
        r'(\[([\x22\x60])en\2,)([\x22\x60])de\3',
        r'\1\2ru\2,\3de\3',
    ),
    # Language names registry: register ``ru`` next to ``en``.
    (
        'ru:"common.language.russian"',
        r'(\{\s*[\x22\x60]?en[\x22\x60]?\s*:\s*[\x22\x60]\s*common\.language\.english[\x22\x60]\s*,)',
        r'\1ru:"common.language.russian",',
    ),
    # Locale normalizer: map ru / ru-* before the fr check.
    (
        'startsWith("ru-"))return"ru";',
        r'(if\((\w+)\.startsWith\([\x22\x60]en[\x22\x60]\)\)return[\x22\x60]en[\x22\x60];)',
        r'\1if(\2==="ru"||\2.startsWith("ru-"))return"ru";',
    ),
    # Dictionary loader: route the ru locale to our dictionary before zh-CN.
    (
        'import("./ru-openchamber.js")',
        r'return\((\w+)===([\x22\x60])zh-CN\2\?await (\w+)\(\(\)=>import\("\./zh-CN-',
        r'return(\1===\2ru\2?await \3(()=>import("./ru-openchamber.js"),[]):\1===\2zh-CN\2?await \3(()=>import("./zh-CN-',
    ),
    # English source dictionary: keep the ru label entry.
    (
        '"common.language.russian":"Russian"',
        r'\{("agents\.builtin\.build"|"quota\.family\.zen":)',
        r'{"common.language.russian":"Russian",\1',
    ),
    # navigator.languages fallback: prefer ru over the hardcoded en default.
    (
        ('return "ru"}', 'return"ru"}'),
        r'(for\((let|const) (\w+) of globalThis\.window\?\.navigator\.languages\?\?\[\]\)\{\2\s*(\w+)=\w+\(\3\);if\(\4\)return \4\}return)\s*[\x22\x60]en[\x22\x60](\})',
        r'\1"ru"\5',
    ),
    # restoreLocale: pass ru as the startup locale.
    (
        ('"ru","startup"', "`ru`,`startup`"),
        r'(restoreLocale:\(\)=>\{(let|const) \w+=\w+,\w+=\w+;[\w$]+\()(?:[\w$]+\(\),(?:"ru",|`ru`,)?)?([\x22\x60])startup\3',
        r'\1\3ru\3,\3startup\3',
    ),
)

# The decorative copy (draft titles, commit jokes) is loaded from a second
# locale registry. Without ``ru`` there the whole React tree fails on startup.
COPY_REPLACEMENTS = (
    (
        'import("./ru-openchamber-copy.js")',
        r'(de:\(\)=>([A-Za-z_$][\w$]*)\(\(\)=>import\("\./de-)',
        r'ru:()=>\2(()=>import("./ru-openchamber-copy.js"),[]),\1',
    ),
)

INTL_REPLACEMENTS = (
    ('ru:"ru-RU"', r'(\{\s*[\x22\x60]?en[\x22\x60]?\s*:\s*[\x22\x60]\s*en-US[\x22\x60]\s*,)', r'\1ru:"ru-RU",'),
)

# The server rejects unknown locale values before saving the profile, and its
# language tables drive the Overview and walkthrough text. Without ``ru`` in
# these lists the UI selects Russian, but the server keeps falling back — and
# settings.json can stop being readable at all.
#
# OpenChamber 2.11+ keeps the web server in the sibling app.asar.unpacked tree
# with hashed chunk names, so server files are found by their markers instead
# of fixed paths. The scan also covers packed asar entries, for versions that
# bundle the server back into the archive.
UNPACKED = ASAR.parent / "app.asar.unpacked"
SERVER_ROOT = "node_modules/@openchamber/web/build/server"
UI_LOCALE_SET_RE = re.compile(r"(UI_LOCALE_VALUES\s*=\s*new Set\(\[)([^\]]*)(\]\))")
LANGUAGE_NAMES_RE = re.compile(r"(LANGUAGE_NAMES\s*=\s*\{)([^}]*)(\})")

# Electron owns separate dictionaries for the application menu, the context
# menu and the tray. They do not share the web UI registry, so ``ru`` has to be
# registered there as well or the desktop shell falls back to English/German.
DESKTOP_ASAR_PATHS = (
    "dist-bundle/main.mjs",
    "dist-bundle/early-startup.mjs",
)

CONTEXT_MENU_RU = {
    "copy": "Копировать",
    "copyImage": "Копировать изображение",
    "copyImageAddress": "Копировать ссылку на изображение",
    "copyLink": "Копировать ссылку",
    "copyVideoAddress": "Копировать ссылку на видео",
    "cut": "Вырезать",
    "inspect": "Проверить",
    "learnSpelling": "Запомнить написание",
    "lookUpSelection": "Найти «{selection}»",
    "paste": "Вставить",
    "saveImage": "Сохранить изображение",
    "saveImageAs": "Сохранить изображение как…",
    "saveLinkAs": "Сохранить ссылку как…",
    "saveVideo": "Сохранить видео",
    "saveVideoAs": "Сохранить видео как…",
    "searchWithGoogle": "Найти в Google «{selection}»",
    "selectAll": "Выбрать всё",
    "services": "Сервисы",
}

MENU_LOCALE_RU = {
    "dock.markAllRead": "Отметить все как прочитанные",
    "dock.unread": "Непрочитанные",
    "dock.untitledSession": "Сессия без названия",
    "app.name": "OpenChamber",
    "splash.connectingTo": "Подключение к {host}…",
    "about": "О OpenChamber",
    "checkForUpdates": "Проверить обновления",
    "settings": "Настройки",
    "reloadWebview": "Перезагрузить интерфейс",
    "restart": "Перезапустить",
    "commandPalette": "Палитра команд",
    "file": "Файл",
    "edit": "Правка",
    "view": "Вид",
    "go": "Переход",
    "window": "Окно",
    "help": "Помощь",
    "newWindow": "Новое окно",
    "newSession": "Новая сессия",
    "newWorktree": "Новый worktree",
    "newMiniChat": "Новое окно Mini Chat",
    "addWorkspace": "Добавить рабочую область",
    "undo": "Отменить",
    "redo": "Повторить",
    "cut": "Вырезать",
    "copy": "Копировать",
    "addSelectionToChat": "Добавить выделенное в чат",
    "paste": "Вставить",
    "selectAll": "Выбрать всё",
    "toggleRightSidebar": "Показать/скрыть правую боковую панель",
    "openGitSidebar": "Открыть панель Git",
    "openFilesSidebar": "Открыть панель файлов",
    "toggleTerminalDock": "Показать/скрыть панель терминала",
    "toggleContextPanelExpanded": "Развернуть или свернуть панель",
    "lightTheme": "Светлая тема",
    "darkTheme": "Тёмная тема",
    "systemTheme": "Системная тема",
    "toggleSessionSidebar": "Показать/скрыть панель сессий",
    "toggleMemoryDebug": "Включить/выключить отладку памяти",
    "toggleDeveloperTools": "Показать/скрыть инструменты разработчика",
    "reload": "Перезагрузить",
    "forceReload": "Принудительно перезагрузить",
    "toggleFullScreen": "Включить/выключить полноэкранный режим",
    "back": "Назад",
    "forward": "Вперёд",
    "previousSession": "Предыдущая сессия",
    "nextSession": "Следующая сессия",
    "previousProject": "Предыдущий проект",
    "nextProject": "Следующий проект",
    "minimize": "Свернуть",
    "zoom": "Масштаб",
    "zoomIn": "Увеличить",
    "zoomOut": "Уменьшить",
    "resetZoom": "Фактический размер",
    "close": "Закрыть",
    "keyboardShortcuts": "Горячие клавиши",
    "showDiagnostics": "Показать диагностику",
    "clearCache": "Очистить кэш",
    "reportABug": "Сообщить об ошибке",
    "suggestFeature": "Предложить функцию",
    "joinDiscord": "Присоединиться к Discord",
    "services": "Сервисы",
    "hide": "Скрыть",
    "hideOthers": "Скрыть остальные",
    "quit": "Выйти",
}

TRAY_LOCALE_RU = {
    "needsAttention": "Требует внимания",
    "allowOnce": "Разрешить один раз",
    "allowAlways": "Разрешать всегда",
    "deny": "Отклонить",
    "openInApp": "Открыть в приложении",
    "more": "ещё {count}…",
    "sessions": "Сессии",
    "noActiveSessions": "Нет активных сессий",
    "untitledSession": "Сессия без названия",
    "usageUsed": "Использование (использовано)",
    "usageRemaining": "Использование (осталось)",
    "showWindow": "Показать окно",
    "hideWindow": "Скрыть окно",
    "showApp": "Показать OpenChamber",
    "quitApp": "Закрыть OpenChamber",
    "sessionFallback": "Сессия",
    "permissionRequest": "Запрос разрешения",
    "question": "Вопрос",
    "tooltipNoSessions": "OpenChamber — нет активных сессий",
    "awaitingApproval": "{count} ожидают одобрения",
    "withErrors": "{count} с ошибками",
    "working": "{count} работают",
    "unread": "{count} непрочитанных",
    "sessionOne": "{count} сессия",
    "sessionFew": "{count} сессии",
    "sessionMany": "{count} сессий",
    "idle": "неактивно",
}

DESKTOP_DICTIONARIES = (
    ("var CONTEXT_MENU_LABEL_DICTIONARIES = {", CONTEXT_MENU_RU),
    ("var MENU_LOCALE_DICTIONARIES = {", MENU_LOCALE_RU),
    ("var TRAY_LOCALE_DICTIONARIES = {", TRAY_LOCALE_RU),
)


def _set_has_ru(body: str) -> bool:
    """Report whether a UI_LOCALE_VALUES set already lists ``ru``."""
    return '"ru"' in body or "'ru'" in body


def _names_has_ru(body: str) -> bool:
    """Report whether a LANGUAGE_NAMES table already lists ``ru``."""
    return re.search(r'(?:^|[{,\s])\s*"ru"\s*:|(?:^|[{,\s])\s*ru\s*:', body) is not None


def _register_ru(text: str) -> tuple[str, bool]:
    """Insert ``ru`` into every locale container; report whether it changed.

    Quote style is irrelevant inside a JS collection, so one style works for
    both the minified and the readable layouts of every server build.
    """
    changed = False

    def patch_set(match: re.Match) -> str:
        nonlocal changed
        if _set_has_ru(match.group(2)):
            return match.group(0)
        changed = True
        return match.group(1) + '"ru",' + match.group(2) + match.group(3)

    def patch_names(match: re.Match) -> str:
        nonlocal changed
        if _names_has_ru(match.group(2)):
            return match.group(0)
        changed = True
        return match.group(1) + 'ru:"Russian",' + match.group(2) + match.group(3)

    patched = UI_LOCALE_SET_RE.sub(patch_set, text)
    patched = LANGUAGE_NAMES_RE.sub(patch_names, patched)
    return patched, changed


def _text_has_locale_markers(text: str) -> bool:
    """Report whether one file carries a locale whitelist or the language table."""
    return (
        UI_LOCALE_SET_RE.search(text) is not None
        or LANGUAGE_NAMES_RE.search(text) is not None
    )


def _text_registers_ru(text: str) -> bool:
    """Report whether every locale container in one file already lists ``ru``."""
    for match in UI_LOCALE_SET_RE.finditer(text):
        if not _set_has_ru(match.group(2)):
            return False
    for match in LANGUAGE_NAMES_RE.finditer(text):
        if not _names_has_ru(match.group(2)):
            return False
    return True


def _unpacked_server_files():
    """Yield every JS file of the unpacked server tree (2.11+ layout)."""
    root = UNPACKED / SERVER_ROOT
    if not root.is_dir():
        return
    for pattern in ("*.js", "*.mjs"):
        for path in sorted(root.rglob(pattern)):
            yield path


def _packed_server_entries(entries: dict) -> list:
    """Return the packed asar entries that could carry the locale lists."""
    return [
        (path, entry)
        for path, entry in entries.items()
        if path.startswith(SERVER_ROOT + "/")
        and (path.endswith(".js") or path.endswith(".mjs"))
    ]


def find_bundle(markers) -> Path:
    """Return the unique asset bundle matching one of the marker sets.

    ``markers`` is either a flat tuple of markers (all must appear in one
    file) or a tuple of marker sets: each set is tried in order and the
    first set that matches at least one file wins, so a stale build and a
    fresh one stay patchable by the same script.
    """
    if markers and isinstance(markers[0], (tuple, list)):
        sets = [tuple(s) for s in markers]
    else:
        sets = [tuple(markers)]
    if not ASSETS.is_dir():
        raise SystemExit(f"Assets directory not found: {ASSETS}")
    for marker_set in sets:
        found = []
        for path in ASSETS.glob("*.js"):
            text = path.read_text(encoding="utf-8", errors="ignore")
            if all(marker in text for marker in marker_set):
                found.append(path)
        if found:
            if len(found) > 1:
                # An update can leave stale chunks next to the new ones. The
                # freshly installed file has the newest timestamp and is the
                # one to patch.
                found.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
                print(
                    f"warning: {len(found)} bundles match markers, using {found[-1].name}",
                    file=sys.stderr,
                )
            return found[-1]
    raise SystemExit(f"Expected one matching bundle, found 0: marker sets={markers}")


def render_dictionary(strings: dict[str, str]) -> str:
    """Render the standalone ES module with the Russian dictionary."""
    body = json.dumps(strings, ensure_ascii=False, separators=(",", ":"))
    return f"const dict={body};export{{dict}};\n"


def patch_bundle(
    text: str, replacements: tuple[tuple[object, str, str], ...]
) -> tuple[str, bool]:
    """Apply idempotent regex edits to a bundle, independent of minified names.

    A sentinel is a substring (or a tuple of substrings) that marks an
    already-patched file; the rule is skipped when any of them is present.
    """
    changed = False
    for sentinel, pattern, replacement in replacements:
        sentinels = sentinel if isinstance(sentinel, tuple) else (sentinel,)
        if any(s in text for s in sentinels):
            continue
        matches = list(re.finditer(pattern, text))
        if len(matches) != 1:
            raise SystemExit(
                f"Expected one match, found {len(matches)}: {pattern[:70]}"
            )
        text = text[: matches[0].start()] + matches[0].expand(replacement) + text[matches[0].end() :]
        changed = True
    return text, changed


def _iter_asar_files(node: dict, prefix: str = ""):
    """Yield every regular file entry from an asar header."""
    for name, entry in node.get("files", {}).items():
        path = f"{prefix}/{name}" if prefix else name
        if "files" in entry:
            yield from _iter_asar_files(entry, path)
        elif "offset" in entry:
            yield path, entry


def _asar_header(data: bytes) -> tuple[dict, int, int]:
    """Parse the asar header and return the header, JSON size and data start."""
    json_size = struct.unpack_from("<I", data, 12)[0]
    header = json.loads(data[16 : 16 + json_size].decode("utf-8"))
    data_start = 8 + struct.unpack_from("<I", data, 4)[0]
    return header, json_size, data_start


def _find_desktop_block(text: str, marker: str) -> tuple[int, int]:
    """Return the exact character range of one desktop locale dictionary."""
    count = text.count(marker)
    if count != 1:
        raise SystemExit(f"desktop dictionary marker found {count} times: {marker}")
    start = text.find(marker)
    match = re.search(r"\n *};", text[start:])
    if match is None:
        raise SystemExit(f"desktop dictionary has no end: {marker}")
    end = start + match.end()
    return start, end


def _render_desktop_locale(values: dict[str, str]) -> str:
    """Render a compact ``ru`` language block for a desktop dictionary."""
    lines = ["  ru: {"]
    lines.extend(
        f"{json.dumps(key)}: {json.dumps(value, ensure_ascii=False)},"
        for key, value in values.items()
    )
    lines.append("  },")
    return "\n".join(lines) + "\n"


def _patch_desktop_block(block: str, values: dict[str, str]) -> str:
    """Add or refresh ``ru`` in one dictionary without changing its byte size."""
    original_size = len(block.encode("utf-8"))
    compact = re.sub(r"\n    (?=\S)", "\n", block)
    rendered = _render_desktop_locale(values)
    pattern = re.compile(r"\n  ru: \{.*?\n  \},", re.DOTALL)
    match = pattern.search(compact)
    if match is not None:
        prefix = compact[: match.start()]
        if prefix.rstrip().endswith("}"):
            index = prefix.rfind("}")
            prefix = prefix[: index + 1] + "," + prefix[index + 1 :]
        compact = prefix + "\n" + rendered.rstrip("\n") + compact[match.end() :]
    else:
        head = compact[:-2].rstrip()
        if head.endswith("}"):
            head = head[:-1] + "},"
        compact = head + "\n" + rendered + "};"
    excess = len(compact.encode("utf-8")) - original_size
    if excess > 0:
        head = compact[:-2]
        spaces = len(head) - len(head.rstrip(" "))
        if spaces < excess:
            raise SystemExit(
                f"desktop dictionary ru block does not fit: {len(compact.encode('utf-8'))} > {original_size}"
            )
        compact = head.rstrip(" ") + " " * (spaces - excess) + "};"
    padding = " " * (original_size - len(compact.encode("utf-8")))
    compact = compact[:-2] + padding + "};"
    if len(compact.encode("utf-8")) != original_size:
        raise SystemExit("desktop dictionary byte size changed")
    return compact


def asar_desktop_ru_enabled() -> bool:
    """Report whether the Electron menu, context menu and tray know ``ru``."""
    if not ASAR.exists():
        return False
    data = ASAR.read_bytes()
    header, _, data_start = _asar_header(data)
    entries = dict(_iter_asar_files(header))
    for path in DESKTOP_ASAR_PATHS:
        entry = entries.get(path)
        if entry is None:
            return False
        start = data_start + int(entry["offset"])
        text = data[start : start + int(entry["size"])].decode("utf-8", errors="ignore")
        for marker, _ in DESKTOP_DICTIONARIES:
            block_start, block_end = _find_desktop_block(text, marker)
            if "\n  ru: {" not in text[block_start:block_end]:
                return False
    return True


def asar_ru_enabled() -> bool:
    """Report whether the server already accepts the Russian locale.

    Reads the real server files — the unpacked tree first (2.11+ layout), then
    packed asar entries. Every file that carries a locale whitelist or the
    language table must already register ``ru``; when no file carries the
    markers, the check cannot fail and reports enabled.
    """
    if UNPACKED.is_dir():
        for path in _unpacked_server_files():
            text = path.read_text(encoding="utf-8", errors="ignore")
            if _text_has_locale_markers(text) and not _text_registers_ru(text):
                return False
    if ASAR.exists():
        data = ASAR.read_bytes()
        header, _, data_start = _asar_header(data)
        for path, entry in _packed_server_entries(dict(_iter_asar_files(header))):
            start = data_start + int(entry["offset"])
            text = data[start : start + int(entry["size"])].decode("utf-8", errors="ignore")
            if _text_has_locale_markers(text) and not _text_registers_ru(text):
                return False
    return True


def patch_asar(check_only: bool = False, backup_record: dict | None = None) -> bool:
    """Register ``ru`` in the server locale lists and the desktop dictionaries.

    ``backup_record`` (optional) is filled with ``{target: backup_path}`` for
    every file a write would touch, so the caller can roll back the whole run.
    """
    if not ASAR.exists():
        raise SystemExit(f"app.asar not found: {ASAR}")
    data = bytearray(ASAR.read_bytes())
    header, json_size, data_start = _asar_header(data)
    entries = dict(_iter_asar_files(header))
    edits = []
    unpacked_edits = []
    # Server locale whitelists: the unpacked tree (2.11+ layout) first, then
    # packed asar entries for versions that bundle the server back in.
    for path in _unpacked_server_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        patched, changed = _register_ru(text)
        if not changed:
            continue
        unpacked_edits.append((path, patched))
        print(f"server locale file needs patch: {path}")
    for path, entry in _packed_server_entries(entries):
        start = data_start + int(entry["offset"])
        size = int(entry["size"])
        patched, changed = _register_ru(
            bytes(data[start : start + size]).decode("utf-8", errors="ignore")
        )
        if not changed:
            continue
        if len(patched.encode("utf-8")) > size:
            # Free the same amount by dropping the source map comment, which
            # is the only disposable part of a bundled server file.
            patched = re.sub(r"\n?//# sourceMappingURL=[^\n]*\n?", "", patched)
            if len(patched.encode("utf-8")) > size:
                raise SystemExit(f"asar entry has no room for the patch: {path}")
        encoded = patched.encode("utf-8")
        edits.append((path, entry, start, size, encoded + b" " * (size - len(encoded))))
        print(f"asar server locale: {path}")
    for path in DESKTOP_ASAR_PATHS:
        entry = entries.get(path)
        if entry is None:
            raise SystemExit(f"asar entry not found: {path}")
        start = data_start + int(entry["offset"])
        size = int(entry["size"])
        text = data[start : start + size].decode("utf-8", errors="ignore")
        changes = []
        for marker, values in DESKTOP_DICTIONARIES:
            block_start, block_end = _find_desktop_block(text, marker)
            block = text[block_start:block_end]
            patched_block = _patch_desktop_block(block, values)
            if patched_block != block:
                changes.append((block_start, block_end, patched_block, marker))
        if changes:
            patched = text
            for block_start, block_end, patched_block, marker in sorted(
                changes, key=lambda change: change[0], reverse=True
            ):
                patched = patched[:block_start] + patched_block + patched[block_end:]
                print(f"asar desktop: {path} — {marker.split('var ')[1].split(' =')[0]}")
            patched_bytes = patched.encode("utf-8")
            if len(patched_bytes) != size:
                raise SystemExit(f"asar entry size changed in {path}")
            edits.append((path, entry, start, size, patched_bytes))
    print(f"asar: edits needed: {bool(edits) or bool(unpacked_edits)}")
    if not edits and not unpacked_edits:
        return False
    if check_only:
        return True
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for path, patched in unpacked_edits:
        backup = BACKUPS / "server" / f"{path.name}.{stamp}.bak"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_bytes(path.read_bytes())
        path.write_text(patched, encoding="utf-8")
        if backup_record is not None:
            backup_record[path] = backup
        print(f"backup: {backup}")
    if not edits:
        return True
    backup = BACKUPS / f"app.asar.{stamp}.bak"
    backup.write_bytes(bytes(data))
    print(f"backup: {backup}")
    if backup_record is not None:
        backup_record[ASAR] = backup
    for path, entry, start, size, patched in edits:
        data[start : start + size] = patched
        integrity = entry.get("integrity")
        if integrity and integrity.get("algorithm") == "SHA256":
            digest = hashlib.sha256(patched).hexdigest()
            integrity["hash"] = digest
            blocks = integrity.get("blocks")
            if blocks is not None:
                block_size = int(integrity.get("blockSize", size))
                if len(blocks) == 1:
                    blocks[0] = digest
                else:
                    block_hashes = [
                        hashlib.sha256(patched[i : i + block_size]).hexdigest()
                        for i in range(0, size, block_size)
                    ]
                    if len(blocks) == len(block_hashes):
                        blocks[:] = block_hashes
        print(f"asar patched: {path}")
    rendered = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(rendered) != json_size:
        raise SystemExit("asar header size changed; refusing to write")
    data[16 : 16 + json_size] = rendered
    ASAR.write_bytes(bytes(data))
    print(f"asar: {ASAR}")
    return True


def _sha256(data: bytes) -> str:
    """Return the SHA-256 digest used for patch snapshots."""
    return hashlib.sha256(data).hexdigest()


def _file_sha256(path: Path) -> str:
    """Hash one file on disk."""
    return _sha256(path.read_bytes())


def _load_state() -> dict | None:
    """Read the last successful patch snapshot, if it exists."""
    if not STATE_FILE.is_file():
        return None
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("version") == 1 else None


def _save_state(state: dict) -> None:
    """Write a patch snapshot outside Git (the state directory is ignored)."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"patch state: {STATE_FILE}")


def build_state(bundles: tuple[Path, ...], strings: dict[str, str]) -> dict:
    """Capture the exact files that make up the installed Russian patch."""
    uk = uk_dictionary_path()
    return {
        "version": 1,
        "updatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "bundles": {path.name: _file_sha256(path) for path in bundles},
        "asar": _file_sha256(ASAR),
        "dictionaries": {
            name: _file_sha256(ASSETS / name) for name in (RU_ASSET, RU_COPY_ASSET)
        },
        "ukSource": {
            "name": uk.name if uk else None,
            "hash": _file_sha256(uk) if uk else None,
        },
        "strings": len(strings),
    }


def report_state(bundles: tuple[Path, ...], strings: dict[str, str]) -> bool:
    """Compare the installed patch with the last snapshot and report drift."""
    state = _load_state()
    if state is None:
        print("patch state: no snapshot — run the patch once to create one")
        return True
    issues = []
    current = {path.name: _file_sha256(path) for path in bundles}
    saved = state.get("bundles", {})
    if set(current) != set(saved):
        issues.append(
            f"bundles changed: saved {sorted(saved)}, now {sorted(current)}"
        )
    for name, digest in current.items():
        if saved.get(name) != digest:
            issues.append(f"{name}: content changed")
    if state.get("asar") != _file_sha256(ASAR):
        issues.append("app.asar: content changed")
    for name in (RU_ASSET, RU_COPY_ASSET):
        path = ASSETS / name
        expected = state.get("dictionaries", {}).get(name)
        actual = _file_sha256(path) if path.is_file() else None
        if expected != actual:
            issues.append(f"{name}: dictionary changed")
    uk = uk_dictionary_path()
    uk_actual = _file_sha256(uk) if uk else None
    if state.get("ukSource", {}).get("hash") != uk_actual:
        issues.append(f"uk source changed: {uk.name if uk else 'none'}")
    installed = ASSETS / RU_ASSET
    installed_bytes = installed.read_bytes() if installed.is_file() else b""
    expected = render_dictionary(strings).encode("utf-8").replace(b"\r\n", b"\n")
    actual = installed_bytes.replace(b"\r\n", b"\n")
    if _sha256(expected) != _sha256(actual):
        issues.append("dictionary stale: translations or source strings changed")
    if issues:
        print("patch state: CHANGED — run the patch with --offline")
        for issue in issues:
            print(f"  - {issue}")
    else:
        print("patch state: unchanged since last patch")
    return bool(issues)


def collect_status() -> dict:
    """Return translation/patch status without touching the network or bundles."""
    uk = load_uk_dictionary()
    cache = _load_cache()
    source = uk_dictionary_path()
    pending = _pending_values(uk, cache)
    target = ASSETS / RU_ASSET
    installed = 0
    if target.exists():
        text = target.read_text(encoding="utf-8", errors="ignore")
        start, end = text.find("{"), text.find("};export")
        if start >= 0 and end > start:
            installed = len(json.loads(text[start : end + 1]))
    uk_keys = len(uk)
    coverage = round(installed / uk_keys, 3) if uk_keys else None
    # Absolute sanity floor (see MIN_UK_SOURCE_KEYS): a collapsed extraction
    # makes every self-referential metric look "consistent"; only this floor
    # can expose it.
    source_suspect = uk_keys < MIN_UK_SOURCE_KEYS
    return {
        "ukSource": source.name if source else None,
        "ukSourceKeys": uk_keys,
        "localeSourceSuspect": source_suspect,
        "dictionaryCoverage": coverage,
        "cachedTranslations": len(cache),
        "pendingTranslations": len(pending),
        "fullyTranslated": not pending,
        "uncoveredSample": uncovered_samples(uk, cache),
        "installedDictionary": installed,
        "manualOverrides": len(RU),
        "aiCorrected": len(_load_ai_overrides()),
        "pendingManualReview": len(_load_verification()["pendingReview"]),
        "serverLocaleRu": asar_ru_enabled(),
        "desktopLocaleRu": asar_desktop_ru_enabled(),
    }


def print_status(as_json: bool = False) -> None:
    """Show translation progress without touching the network or bundles."""
    status = collect_status()
    if as_json:
        print(json.dumps(status, ensure_ascii=True, indent=2))
        return
    print(f"uk source: {status['ukSource'] or 'none'}")
    print(f"uk source keys: {status['ukSourceKeys']} (suspect: {status['localeSourceSuspect']})")
    print(f"dictionary coverage: {status['dictionaryCoverage']}")
    print(f"cached translations: {status['cachedTranslations']}")
    print(f"pending translations: {status['pendingTranslations']}")
    if not status["fullyTranslated"]:
        print("untranslated strings (UI falls back to English), sample:")
        for item in status["uncoveredSample"][:10]:
            print(f"  {item}")
    print(f"installed dictionary: {status['installedDictionary']} strings")
    print(f"manual overrides: {status['manualOverrides']}")
    print(f"ai-corrected overrides: {status['aiCorrected']}")
    print(f"pending manual review: {status['pendingManualReview']}")
    print(f"server locale ru: {'yes' if status['serverLocaleRu'] else 'no'}")
    print(f"desktop locale ru: {'yes' if status['desktopLocaleRu'] else 'no'}")


HEAL_LOG = ROOT / "state" / "heal.log"


def _log_heal(message: str) -> None:
    """Append one timestamped line to the scheduler's log."""
    line = f"{datetime.now().astimezone().isoformat(timespec='seconds')} {message}"
    HEAL_LOG.parent.mkdir(parents=True, exist_ok=True)
    with HEAL_LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(line)


def heal_needed() -> tuple[bool, str]:
    """Report whether an offline patch is needed and why, without writing files."""
    bundles = (
        (find_bundle(I18N_MARKERS), MAIN_REPLACEMENTS),
        (find_bundle(INTL_MARKER_SETS), INTL_REPLACEMENTS),
        (find_bundle(COPY_MARKER_SETS), COPY_REPLACEMENTS),
    )
    strings = all_strings(allow_network=False)
    reasons = []
    for bundle, replacements in bundles:
        _, changed = patch_bundle(
            bundle.read_text(encoding="utf-8", errors="ignore"), replacements
        )
        if changed:
            reasons.append(f"{bundle.name}: needs patch")
    with contextlib.redirect_stdout(io.StringIO()):
        if patch_asar(check_only=True):
            reasons.append("server locale / desktop dictionaries: needs patch")
    expected = render_dictionary(strings).encode("utf-8").replace(b"\r\n", b"\n")
    for name in (RU_ASSET, RU_COPY_ASSET):
        if not (ASSETS / name).is_file():
            reasons.append(f"{name}: missing")
    installed = ASSETS / RU_ASSET
    if installed.is_file():
        actual = installed.read_bytes().replace(b"\r\n", b"\n")
        if _sha256(expected) != _sha256(actual):
            reasons.append("dictionary: stale")
    state = _load_state()
    names = {bundle.name for bundle, _ in bundles}
    if state is None or set(state.get("bundles", {})) != names:
        reasons.append("patch state: stale")
    return bool(reasons), "; ".join(reasons)


def _rollback(written: list[tuple[Path, Path | None]], created: list[Path]) -> None:
    """Undo a failed patch: restore every backup and remove every created file."""
    print("rollback: restoring pre-patch files")
    for target, backup in written:
        if backup is None or not backup.is_file():
            print(f"rollback: no backup for {target}")
            continue
        try:
            shutil.copy2(backup, target)
            print(f"rollback: restored {target}")
        except OSError as exc:
            print(f"rollback: FAILED to restore {target}: {exc}")
    for target in created:
        try:
            target.unlink()
            print(f"rollback: removed {target}")
        except OSError as exc:
            print(f"rollback: FAILED to remove {target}: {exc}")


def apply_patch(check_only: bool = False, offline: bool = False) -> None:
    """Check or apply the Russian locale patch."""
    bundles = (
        (find_bundle(I18N_MARKERS), MAIN_REPLACEMENTS),
        (find_bundle(INTL_MARKER_SETS), INTL_REPLACEMENTS),
        (find_bundle(COPY_MARKER_SETS), COPY_REPLACEMENTS),
    )
    strings = all_strings(allow_network=not offline)
    paths = tuple(bundle for bundle, _ in bundles)
    print(f"manual strings: {len(RU)}, total: {len(strings)}")
    edits = []
    for bundle, replacements in bundles:
        text = bundle.read_text(encoding="utf-8", errors="ignore")
        patched_text, changed = patch_bundle(text, replacements)
        print(f"bundle: {bundle} — edit needed: {changed}")
        edits.append((bundle, patched_text, changed))
    asar_backups: dict[Path, Path] = {}
    asar_needed = patch_asar(check_only=check_only, backup_record=asar_backups)
    if check_only:
        state_changed = report_state(paths, strings)
        uk = load_uk_dictionary()
        cache = _load_cache()
        pending = _pending_values(uk, cache)
        uk_keys = len(uk)
        coverage = round(len(strings) / uk_keys, 3) if uk_keys else None
        # Absolute sanity floor: the app's locale source has thousands of
        # keys. If extraction collapses (e.g. a minifier quote-style change
        # silently starves the regex), every self-referential metric above
        # would still look "consistent" — only this floor is measured
        # against an absolute value and can catch that.
        source_suspect = uk_keys < MIN_UK_SOURCE_KEYS
        clean = (
            not any(changed for _, _, changed in edits)
            and not bool(asar_needed)
            and not state_changed
            and not source_suspect
        )
        return {
            "check": True,
            "clean": clean,
            "manualStrings": len(RU),
            "totalStrings": len(strings),
            "pendingTranslations": len(pending),
            "fullyTranslated": not pending,
            "uncoveredSample": uncovered_samples(uk, cache, limit=20),
            "ukSourceKeys": uk_keys,
            "dictionaryCoverage": coverage,
            "localeSourceSuspect": source_suspect,
            "bundles": {
                bundle.name: changed for bundle, _, changed in edits
            },
            "asarNeeded": bool(asar_needed),
            "stateChanged": state_changed,
        }
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    # Every file this run overwrites or creates, plus the backup that can
    # restore it, so a failed post-write verification can undo the whole patch.
    written: list[tuple[Path, Path | None]] = list(asar_backups.items())
    created: list[Path] = []
    expected: dict[Path, bytes] = {}
    for bundle, patched_text, changed in edits:
        if not changed:
            continue
        backup = BACKUPS / f"{bundle.name}.{stamp}.bak"
        backup.write_bytes(bundle.read_bytes())
        print(f"backup: {backup}")
        bundle.write_text(patched_text, encoding="utf-8")
        written.append((bundle, backup))
        expected[bundle] = patched_text.encode("utf-8")
    dictionary_text = render_dictionary(strings)
    target = ASSETS / RU_ASSET
    if target.is_file():
        backup = BACKUPS / f"{target.name}.{stamp}.bak"
        backup.write_bytes(target.read_bytes())
        written.append((target, backup))
    else:
        created.append(target)
    target.write_text(dictionary_text, encoding="utf-8")
    expected[target] = dictionary_text.encode("utf-8")
    print(f"dictionary: {target}")
    if not RU_COPY_SOURCE.is_file():
        raise SystemExit(f"Russian copy template not found: {RU_COPY_SOURCE}")
    copy_target = ASSETS / RU_COPY_ASSET
    if copy_target.is_file():
        backup = BACKUPS / f"{copy_target.name}.{stamp}.bak"
        backup.write_bytes(copy_target.read_bytes())
        written.append((copy_target, backup))
    else:
        created.append(copy_target)
    copy_bytes = RU_COPY_SOURCE.read_bytes()
    copy_target.write_bytes(copy_bytes)
    expected[copy_target] = copy_bytes
    print(f"copy dictionary: {copy_target}")

    # Post-write verification: re-read every file we just wrote and compare
    # hashes (normalising line endings the way heal_needed does), and check the
    # asar markers. Anything not matching means the install is not in the state
    # we intended — roll the whole run back instead of leaving a half-patch.
    failures = []
    for path, expected_bytes in expected.items():
        try:
            actual = path.read_bytes()
        except OSError as exc:
            failures.append(f"{path.name}: unreadable ({exc})")
            continue
        if _sha256(actual.replace(b"\r\n", b"\n")) != _sha256(
            expected_bytes.replace(b"\r\n", b"\n")
        ):
            failures.append(f"{path.name}: content mismatch after write")
    for path in created:
        if not path.is_file():
            failures.append(f"{path.name}: missing after write")
    if not asar_ru_enabled():
        failures.append("server locale files: ru registration missing")
    if not asar_desktop_ru_enabled():
        failures.append("app.asar: desktop dictionaries missing ru")
    if failures:
        print(f"RU_PATCH_VERIFY_FAILED: {'; '.join(failures)}")
        _rollback(written, created)
        raise SystemExit("RU_PATCH_VERIFY_FAILED")
    print("RU_PATCH_VERIFY_OK: every written file re-read and verified")

    state = build_state(paths, strings)
    state["backups"] = {path.name: str(backup) for path, backup in written if backup}
    _save_state(state)
    return {
        "check": False,
        "applied": True,
        "manualStrings": len(RU),
        "totalStrings": len(strings),
        "bundles": {
            bundle.name: changed for bundle, _, changed in edits
        },
        "asarNeeded": bool(asar_needed),
        "stateChanged": True,
    }


def _cli_option(name: str) -> str | None:
    """Return the value of ``--name value`` or ``--name=value``."""
    args = sys.argv[1:]
    for index, arg in enumerate(args):
        if arg == name and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


def main() -> None:
    """Check, report status, heal silently or apply the Russian locale patch."""
    # The console here is usually cp1251 (Windows), which cannot encode every
    # character the Russian/Ukrainian samples contain. Reconfigure the output
    # streams to replace undecodable characters instead of raising, so a full
    # status report can never crash the run mid-print.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass
    json_mode = "--json" in sys.argv
    if "--verify" in sys.argv:
        keys_raw = _cli_option("--keys")
        keys = [item.strip() for item in keys_raw.split(",") if item.strip()] if keys_raw else None
        limit_raw = _cli_option("--limit")
        limit = None
        if limit_raw is not None:
            try:
                limit = int(limit_raw)
            except ValueError as exc:
                raise SystemExit("--limit expects an integer") from exc
        offline_verify = "--offline" in sys.argv
        report = verify_translations(
            allow_network=not offline_verify,
            keys=keys,
            limit=limit,
            allow_judge=not offline_verify,
        )
        print_verify_report(report, as_json=json_mode)
        if report.get("errors") and report.get("candidates", 0) == 0:
            raise SystemExit(1)
        return
    if "--status" in sys.argv:
        print_status(as_json=json_mode)
        return
    if "--heal" in sys.argv:
        try:
            needed, reason = heal_needed()
            if not needed:
                _log_heal("patch already current")
                return
            _log_heal(f"applying patch: {reason}")
            with contextlib.redirect_stdout(io.StringIO()):
                apply_patch(check_only=False, offline=True)
            _log_heal("patch applied; restart OpenChamber to use it")
        except SystemExit as exc:
            _log_heal(f"ERROR: {exc}")
            raise
        return
    check_only = "--check" in sys.argv
    offline = check_only or "--offline" in sys.argv
    if json_mode:
        with contextlib.redirect_stdout(io.StringIO()):
            result = apply_patch(check_only=check_only, offline=offline)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return
    apply_patch(check_only=check_only, offline=offline)


if __name__ == "__main__":
    main()
