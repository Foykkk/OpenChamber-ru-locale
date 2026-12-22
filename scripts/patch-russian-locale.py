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
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import struct
import sys
import time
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
STATE_FILE = ROOT / "state" / "ru-patch-state.json"
TRANSLATE_URL = "https://translate.google.com/translate_a/single"
TRANSLATE_CLIENTS = ("gtx", "at", "chrome")
TRANSLATE_WORKERS = 4
TRANSLATE_RETRIES = 3
MAX_TRANSLATE_FAILURES = 20
PLACEHOLDER_RE = re.compile(r"\{[^{}\n]+\}|\$\{[^}\n]+\}|`[^`\n]+`|<[^<>\n]+>")
CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
# Markers shared by the stable and canary builds. Minified variable names
# change between releases, so only source-level literals are used here.
I18N_MARKERS = (
    "openchamber.i18n.v1",
    "common.language.english",
    "navigator.languages",
    'e==="zh-CN"?await',
)
INTL_MARKERS = ('en:"en-US"', "getIntlLocale", "LOCALES")
COPY_MARKERS = ('draftTitle:{everyday:', "netDeletionCommit", 'new Set(["en"])')

# Russian strings are adapted from the human-made Ukrainian locale and the
# English source. Technical names (Git, MCP, worktree, Mini Chat) stay as is.
RU = {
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


def load_uk_dictionary() -> dict[str, str]:
    """Read the built-in human-made Ukrainian dictionary from JS assets."""
    path = uk_dictionary_path()
    if path is None:
        return {}
    text = path.read_text(encoding="utf-8", errors="ignore")
    result = {}
    for match in re.finditer(r'"([\w.\-]+)":"((?:[^"\\]|\\.)*)"', text):
        try:
            result[match.group(1)] = json.loads(f'"{match.group(2)}"')
        except (ValueError, UnicodeDecodeError):
            continue
    return result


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


def _translate_one(value: str) -> str:
    """Translate a single Ukrainian string, with short retries on failure."""
    protected, tokens = _protect(value)
    for attempt in range(TRANSLATE_RETRIES):
        client = TRANSLATE_CLIENTS[attempt % len(TRANSLATE_CLIENTS)]
        url = TRANSLATE_URL + "?" + urllib.parse.urlencode(
            {"client": client, "sl": "uk", "tl": "ru", "dt": "t", "q": protected}
        )
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with urllib.request.urlopen(request, timeout=25) as response:
                payload = json.load(response)
            return _restore("".join(segment[0] for segment in payload[0]), tokens)
        except (OSError, ValueError, IndexError, TypeError):
            if attempt == TRANSLATE_RETRIES - 1:
                raise
            time.sleep(2 + attempt)
    raise RuntimeError("unreachable")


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
                            f"rate limited after {done} translations, stopping",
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
    """Return the automatic broad dictionary with manual overrides on top."""
    return {**expand_from_ukrainian(allow_network), **RU}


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


# (sentinel of an already patched build, pattern, replacement). The regexes
# deliberately capture minified identifiers instead of naming them, so a new
# stable/canary bundle does not require editing this file again.
MAIN_REPLACEMENTS = (
    ('"en","ru","de"', r'(\["en",)"de"', r'\1"ru","de"'),
    (
        'ru:"common.language.russian"',
        r'(\{en:"common\.language\.english",)',
        r'\1ru:"common.language.russian",',
    ),
    (
        'if(t==="ru"||t.startsWith("ru-"))return"ru";',
        r'(if\(t\.startsWith\("en"\)\)return"en";)',
        r'\1if(t==="ru"||t.startsWith("ru-"))return"ru";',
    ),
    (
        'import("./ru-openchamber.js")',
        r'return\(e==="zh-CN"\?await (\w+)\(\(\)=>import\("\./zh-CN-',
        r'return(e==="ru"?await \1(()=>import("./ru-openchamber.js"),[]):e==="zh-CN"?await \1(()=>import("./zh-CN-',
    ),
    (
        '"common.language.russian":"Russian"',
        r'\{("agents\.builtin\.build"|"quota\.family\.zen":)',
        r'{"common.language.russian":"Russian",\1',
    ),
    (
        '"ru"}',
        r'(for\(const s of globalThis\.window\?\.navigator\.languages\?\?\[\]\)\{const n=\w+\(s\);if\(n\)return n\}return )\w+(\})',
        r'\1"ru"\2',
    ),
    (
        'h("ru","startup"',
        r'(restoreLocale:\(\)=>\{const \w+=\w+,\w+=\w+;h\()(?:\w+\(\),(?:"ru",)?)?("startup")',
        r'\1"ru",\2',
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
    ('ru:"ru-RU"', r'(\{en:"en-US",)', r'\1ru:"ru-RU",'),
)

# The server rejects unknown locale values before saving the profile. Without
# these two edits the UI selects Russian, but the profile keeps the previous
# language and overwrites the local choice on the next start.
ASAR_SETTINGS_PATH = (
    "node_modules/@openchamber/web/build/server/lib/settings/settings-helpers.js"
)
ASAR_LANGUAGES_PATH = (
    "node_modules/@openchamber/web/build/server/lib/walkthrough/languages.js"
)
# 2.9 duplicates the locale whitelist in the bundled server entry point.
ASAR_DESKTOP_PATH = "node_modules/@openchamber/web/build/server/desktop.js"
#
# Each entry is an ordered list of (old, new) variants: the readable 2.8
# layout first, then the minified 2.9+ layout. The first variant that matches
# wins, and a file that already contains one of the new markers is skipped.
ASAR_SETTINGS_PATH_VARIANTS = (
    (
        "const UI_LOCALE_VALUES = new Set(['en', 'de', 'fr', 'nl', 'zh-CN', "
        "'zh-TW', 'uk', 'es', 'pt-BR', 'ko', 'pl', 'ja', 'tr', 'ar', 'he']);",
        "const UI_LOCALE_VALUES = new Set(['en','ru','de','fr','nl','zh-CN',"
        "'zh-TW','uk','es','pt-BR','ko','pl','ja','tr','ar','he']);",
    ),
    (
        'UI_LOCALE_VALUES=new Set(["en","de","fr","nl","zh-CN","zh-TW","uk",'
        '"es","pt-BR","ko","pl","ja","tr","ar","he","it","gl"])',
        'UI_LOCALE_VALUES=new Set(["en","ru","de","fr","nl","zh-CN","zh-TW",'
        '"uk","es","pt-BR","ko","pl","ja","tr","ar","he","it","gl"])',
    ),
    (
        'UI_LOCALE_VALUES=new Set(["en","de","fr","nl","zh-CN","zh-TW","uk",'
        '"es","pt-BR","ko","pl","ja","tr","ar","he"])',
        'UI_LOCALE_VALUES=new Set(["en","ru","de","fr","nl","zh-CN","zh-TW",'
        '"uk","es","pt-BR","ko","pl","ja","tr","ar","he"])',
    ),
)
ASAR_LANGUAGES_PATH_VARIANTS = (
    (
        """    he: 'Hebrew',
};
const isLanguageTag = (value) => typeof value === 'string';
const isSupportedLanguage = (value) => Object.hasOwn(LANGUAGE_NAMES, value);
export function normalizeLanguage(value) {
    if (!isLanguageTag(value) || !value)
        return DEFAULT_LANGUAGE;
    if (isSupportedLanguage(value))
        return value;
    const normalized = value.toLowerCase().replace(/_/g, '-');
    const match = Object.keys(LANGUAGE_NAMES).filter(isSupportedLanguage).find((tag) => {
        const lower = tag.toLowerCase();
        return lower === normalized || normalized.startsWith(`${lower}-`);
    });
    if (match)
        return match;
    const base = normalized.split('-')[0];
    const baseMatch = Object.keys(LANGUAGE_NAMES).filter(isSupportedLanguage).find((tag) => tag.toLowerCase() === base);
    return baseMatch ?? DEFAULT_LANGUAGE;
}
export function languageName(language) {
    return LANGUAGE_NAMES[language] ?? LANGUAGE_NAMES[DEFAULT_LANGUAGE];
}""",
        """    he:'Hebrew',
    ru:'Russian',
};
const isLanguageTag=(value)=>typeof value==='string';
const isSupportedLanguage=(value)=>Object.hasOwn(LANGUAGE_NAMES,value);
export function normalizeLanguage(value){
    if(!isLanguageTag(value)||!value)
        return DEFAULT_LANGUAGE;
    if(isSupportedLanguage(value))
        return value;
    const normalized=value.toLowerCase().replace(/_/g,'-');
    const match=Object.keys(LANGUAGE_NAMES).filter(isSupportedLanguage).find((tag)=>{
        const lower=tag.toLowerCase();
        return lower===normalized||normalized.startsWith(`${lower}-`);
    });
    if(match)
        return match;
    const base=normalized.split('-')[0];
    const baseMatch=Object.keys(LANGUAGE_NAMES).filter(isSupportedLanguage).find((tag)=>tag.toLowerCase()===base);
    return baseMatch??DEFAULT_LANGUAGE;
}
export function languageName(language){
    return LANGUAGE_NAMES[language]??LANGUAGE_NAMES[DEFAULT_LANGUAGE];
}""",
    ),
    (
        ',he:"Hebrew",it:"Italian",gl:"Galician"};',
        ',he:"Hebrew",it:"Italian",gl:"Galician",ru:"Russian"};',
    ),
    (
        ',he:"Hebrew"}',
        ',he:"Hebrew",ru:"Russian"}',
    ),
)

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


def _apply_asar_variants(
    blob: bytes, variants: tuple[tuple[str, str], ...], path: str
) -> tuple[bytes, bool]:
    """Apply the first matching locale edit while keeping the entry size."""
    text = blob.decode("utf-8")
    if any(new in text for _, new in variants):
        return blob, False
    for old, new in variants:
        if text.count(old) != 1:
            continue
        text = text.replace(old, new, 1)
        encoded = text.encode("utf-8")
        if len(encoded) > len(blob):
            # Free the same amount by dropping the source map comment, which
            # is the only disposable part of a bundled server file.
            trimmed = re.sub(r"\n?//# sourceMappingURL=[^\n]*\n?", "", text)
            encoded = trimmed.encode("utf-8")
            if len(encoded) > len(blob):
                raise SystemExit(f"asar entry has no room for the patch: {path}")
        return encoded + b" " * (len(blob) - len(encoded)), True
    raise SystemExit(f"asar marker not found in {path}: {variants[0][0][:70]}")


ASAR_REPLACEMENTS = {
    ASAR_SETTINGS_PATH: ASAR_SETTINGS_PATH_VARIANTS,
    ASAR_LANGUAGES_PATH: ASAR_LANGUAGES_PATH_VARIANTS,
    ASAR_DESKTOP_PATH: ASAR_SETTINGS_PATH_VARIANTS,
}


def find_bundle(markers: tuple[str, ...]) -> Path:
    """Return the unique asset bundle matching all given markers."""
    found = []
    if not ASSETS.is_dir():
        raise SystemExit(f"Assets directory not found: {ASSETS}")
    for path in ASSETS.glob("*.js"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if all(marker in text for marker in markers):
            found.append(path)
    if not found:
        raise SystemExit(f"Expected one matching bundle, found 0: markers={markers}")
    if len(found) > 1:
        # An update can leave stale chunks next to the new ones. The freshly
        # installed file has the newest timestamp and is the one to patch.
        found.sort(key=lambda path: (path.stat().st_mtime_ns, path.name))
        print(
            f"warning: {len(found)} bundles match markers, using {found[-1].name}",
            file=sys.stderr,
        )
    return found[-1]


def render_dictionary(strings: dict[str, str]) -> str:
    """Render the standalone ES module with the Russian dictionary."""
    body = json.dumps(strings, ensure_ascii=False, separators=(",", ":"))
    return f"const dict={body};export{{dict}};\n"


def patch_bundle(
    text: str, replacements: tuple[tuple[str, str, str], ...]
) -> tuple[str, bool]:
    """Apply idempotent regex edits to a bundle, independent of minified names."""
    changed = False
    for sentinel, pattern, replacement in replacements:
        if sentinel in text:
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
    """Report whether the server already accepts the Russian locale."""
    if not ASAR.exists():
        return False
    data = ASAR.read_bytes()
    header, _, data_start = _asar_header(data)
    entries = dict(_iter_asar_files(header))
    # OpenChamber 2.11.2 bundles the web server into dist-bundle/main.mjs
    # instead of keeping these three server files as separate ASAR entries.
    # The web bundle is checked independently; absent legacy entries are expected.
    legacy_present = any(path in entries for path in ASAR_REPLACEMENTS)
    if not legacy_present:
        return True
    for path, variants in ASAR_REPLACEMENTS.items():
        entry = entries.get(path)
        if entry is None:
            return False
        start = data_start + int(entry["offset"])
        blob = data[start : start + int(entry["size"])]
        if not any(new.encode() in blob for _, new in variants):
            return False
    return True


def patch_asar(check_only: bool = False) -> bool:
    """Register ``ru`` in the server and desktop locale lists in ``app.asar``."""
    if not ASAR.exists():
        raise SystemExit(f"app.asar not found: {ASAR}")
    data = bytearray(ASAR.read_bytes())
    header, json_size, data_start = _asar_header(data)
    entries = dict(_iter_asar_files(header))
    edits = []
    legacy_present = any(path in entries for path in ASAR_REPLACEMENTS)
    if legacy_present:
        for path, variants in ASAR_REPLACEMENTS.items():
            entry = entries.get(path)
            if entry is None:
                missing = ', '.join(path for path in ASAR_REPLACEMENTS if path not in entries)
                raise SystemExit(f"asar entry not found: {missing}")
            start = data_start + int(entry["offset"])
            size = int(entry["size"])
            patched, changed = _apply_asar_variants(
                bytes(data[start : start + size]), variants, path
            )
            if changed:
                if len(patched) != size:
                    raise SystemExit(f"asar entry size changed in {path}")
                edits.append((path, entry, start, size, patched))
    else:
        print("asar: legacy server entries absent; using bundled dist-bundle")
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
    print(f"asar: edits needed: {bool(edits)}")
    if not edits or check_only:
        return bool(edits)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = BACKUPS / f"app.asar.{stamp}.bak"
    backup.write_bytes(bytes(data))
    print(f"backup: {backup}")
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
    return {
        "ukSource": source.name if source else None,
        "cachedTranslations": len(cache),
        "pendingTranslations": len(pending),
        "fullyTranslated": not pending,
        "uncoveredSample": uncovered_samples(uk, cache),
        "installedDictionary": installed,
        "manualOverrides": len(RU),
        "serverLocaleRu": asar_ru_enabled(),
        "desktopLocaleRu": asar_desktop_ru_enabled(),
    }


def print_status(as_json: bool = False) -> None:
    """Show translation progress without touching the network or bundles."""
    status = collect_status()
    if as_json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return
    print(f"uk source: {status['ukSource'] or 'none'}")
    print(f"cached translations: {status['cachedTranslations']}")
    print(f"pending translations: {status['pendingTranslations']}")
    if not status["fullyTranslated"]:
        print("untranslated strings (UI falls back to English), sample:")
        for item in status["uncoveredSample"][:10]:
            print(f"  {item}")
    print(f"installed dictionary: {status['installedDictionary']} strings")
    print(f"manual overrides: {status['manualOverrides']}")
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
        (find_bundle(INTL_MARKERS), INTL_REPLACEMENTS),
        (find_bundle(COPY_MARKERS), COPY_REPLACEMENTS),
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
            reasons.append("app.asar: needs patch")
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


def apply_patch(check_only: bool = False, offline: bool = False) -> None:
    """Check or apply the Russian locale patch."""
    bundles = (
        (find_bundle(I18N_MARKERS), MAIN_REPLACEMENTS),
        (find_bundle(INTL_MARKERS), INTL_REPLACEMENTS),
        (find_bundle(COPY_MARKERS), COPY_REPLACEMENTS),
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
    asar_needed = patch_asar(check_only=check_only)
    if check_only:
        state_changed = report_state(paths, strings)
        uk = load_uk_dictionary()
        cache = _load_cache()
        pending = _pending_values(uk, cache)
        clean = (
            not any(changed for _, _, changed in edits)
            and not bool(asar_needed)
            and not state_changed
        )
        return {
            "check": True,
            "clean": clean,
            "manualStrings": len(RU),
            "totalStrings": len(strings),
            "pendingTranslations": len(pending),
            "fullyTranslated": not pending,
            "uncoveredSample": uncovered_samples(uk, cache, limit=20),
            "bundles": {
                bundle.name: changed for bundle, _, changed in edits
            },
            "asarNeeded": bool(asar_needed),
            "stateChanged": state_changed,
        }
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for bundle, patched_text, changed in edits:
        if not changed:
            continue
        backup = BACKUPS / f"{bundle.name}.{stamp}.bak"
        backup.write_bytes(bundle.read_bytes())
        print(f"backup: {backup}")
        bundle.write_text(patched_text, encoding="utf-8")
    target = ASSETS / RU_ASSET
    target.write_text(render_dictionary(strings), encoding="utf-8")
    print(f"dictionary: {target}")
    if not RU_COPY_SOURCE.is_file():
        raise SystemExit(f"Russian copy template not found: {RU_COPY_SOURCE}")
    copy_target = ASSETS / RU_COPY_ASSET
    copy_target.write_bytes(RU_COPY_SOURCE.read_bytes())
    print(f"copy dictionary: {copy_target}")
    _save_state(build_state(paths, strings))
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


def main() -> None:
    """Check, report status, heal silently or apply the Russian locale patch."""
    json_mode = "--json" in sys.argv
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
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    apply_patch(check_only=check_only, offline=offline)


if __name__ == "__main__":
    main()
