"""Built-in startup translations for the desktop GUI (Russian and English).

The catalogues are deliberately self-contained until the packaged resource
catalogues are introduced in a later stage. Every user-visible string is
looked up through :func:`tr`; keys are stable English identifiers and both
languages must use the same format placeholders.
"""

from __future__ import annotations

from string import Formatter

DEFAULT_LANGUAGE = "ru"
SUPPORTED_LANGUAGES = ("ru", "en")

CATALOGS: dict[str, dict[str, str]] = {
    "ru": {
        "window.title": "OpenCode Provider Sync",
        "nav.overview": "Обзор",
        "nav.models": "Модели и провайдеры",
        "nav.sync": "Синхронизация",
        "nav.settings": "Настройки",
        "nav.backups": "Резервные копии",
        "nav.journal": "Журнал",
        "page.placeholder": "Раздел «{section}» будет добавлен на следующем этапе.",
        "target.none": "Цель: не выбрана",
        "target.selected": "Цель: {target}",
        "status.ready": "Готово",
        "status.running": "Выполняется: {kind}",
        "status.running_phase": "Выполняется: {kind} · {phase}",
        "status.completed": "Операция завершена",
        "status.cancelling": "Отмена…",
        "status.cancelled": "Отменено",
        "status.failed": "Ошибка операции",
        "action.cancel": "Отмена",
        "progress.accessible": "Прогресс",
        "navigation.accessible": "Разделы",
    },
    "en": {
        "window.title": "OpenCode Provider Sync",
        "nav.overview": "Overview",
        "nav.models": "Models and providers",
        "nav.sync": "Synchronization",
        "nav.settings": "Settings",
        "nav.backups": "Backups",
        "nav.journal": "Journal",
        "page.placeholder": "The “{section}” section will be added in a later stage.",
        "target.none": "Target: not selected",
        "target.selected": "Target: {target}",
        "status.ready": "Ready",
        "status.running": "Running: {kind}",
        "status.running_phase": "Running: {kind} · {phase}",
        "status.completed": "Operation completed",
        "status.cancelling": "Cancelling…",
        "status.cancelled": "Cancelled",
        "status.failed": "Operation failed",
        "action.cancel": "Cancel",
        "progress.accessible": "Progress",
        "navigation.accessible": "Sections",
    },
}


def placeholder_names(template: str) -> set[str]:
    """Return the root names of all format placeholders in *template*."""
    names: set[str] = set()
    for _literal, field_name, _format_spec, _conversion in Formatter().parse(template):
        if field_name:
            root = field_name.split(".", 1)[0].split("[", 1)[0]
            names.add(root)
    return names


def tr(key: str, *, language: str = DEFAULT_LANGUAGE, **params: object) -> str:
    """Translate *key* in *language* and substitute format *params*."""
    catalog = CATALOGS.get(language, CATALOGS[DEFAULT_LANGUAGE])
    template = catalog.get(key)
    if template is None:
        template = CATALOGS[DEFAULT_LANGUAGE].get(key, key)
    return template.format(**params)
