# A32.3 · Адресная приёмка F4

**GO S09** · 18.12.2026. Полный K пройден, Б1–Б4 закрыты. В проверенных путях непосредственных регрессий F4 не выявлено. Решение разрешает начать разработку S09. Готовность к выпуску 0.3.0 не оценивалась.

## Ревизия и границы

Ветка `master`, HEAD `63ae870cffa9cc779df0809cdd69f4dd3f179afe`. После проверенной `419bc3b` добавлены [отчёт A32.2](GUI_AUDIT_A_RECHECK_2.md) в `6c3dc1e` и F4 в `63ae870`. В F4 изменены три модуля (+74/−31), дополнены пять тестовых файлов и обновлены пять документов. В `state.py` изменены проверка метки и текст отказа, в `sync.py` и `recovery.py` учтён путь из FileVersion, в `recovery.py` также скорректированы рекомендации и подготовка restore.

Исходный `git status --short` совпал со статусом после K и опытов. Эти файлы не использовались.

```text
?? docs/V0.2.0_RELEASE_REPORT.md
?? providers.json
?? providers_today.json
```

## Полный K по §9

Windows, PowerShell, Python 3.12.10 из `.venv`, импорт из `src`. Изолированы профиль, каталоги приложения, временные файлы и кеши. Предварительная проверка Git Bash в песочнице дала ошибку MSYS `0xC0000022`. Вне неё проверен Git Bash 5.3.9(1), там же с временным профилем один раз выполнен pytest.

| Команда | Результат |
|---|---|
| `python -m ruff format --check src tests` | 56 файлов, формат соблюдён |
| `python -m ruff check src tests` | Замечаний нет |
| `python -m mypy src` | 22 модуля, 0 ошибок |
| `python -m pytest -q -m "not integration" --ignore=tests/gui -p no:cacheprovider --junitxml=<temp>/k.xml --tb=short` | 735 собрано, **732 passed**, 0 failed, 0 skipped, 3 deselected, 54,63 с |
| `python -m opencode_provider_sync --version` | `opencode-provider-sync 0.2.0` |
| `git diff --check`, `git status --short` | Оба кода 0, статус выше |

Единственное предупреждение pytest касалось перехода от testpaths к рекурсивному поиску. По JUnit XML все выполненные случаи относятся к 30 отслеживаемым модулям tests. Из K по маркеру integration исключены два живых теста OpenRouter и реальный захват OpenCode. G и B относятся к последующим этапам.

## Независимые опыты

Один проверяющий. Временный драйвер вне src и tests создавал отдельные цели, TOML и данные модели `lab/river`. Ответы OpenRouter подменены на уровне opener, подключения запрещены. Базовый вызов CLI — `update --yes --no-cache` с явными путями config и settings, провайдерами Alpha и Bravo. Сравнение байтов различало отсутствующий и пустой файл.

| Сценарий | Наблюдение | Итог |
|---|---|---|
| Б1 · Составная метка Auto | Для `provider_name="auto"`, `tag="openrouter"` и точного pin в schema 1 проверены `Provider: auto (openrouter)` и тот же id с ` \| High` и effort high. Оба валидатора отвергли обе записи. CLI 1, config и state побайтно прежние. | Закрыто |
| Б2 · FileVersion | Для last_target с `min_providers=2` и пустого lock цели переданы загруженные настройки и `FileVersion.from_path` без settings_path. В каждом случае run_update, prepare_update и прямой commit_pair дали SettingsError. До apply дело не дошло. Во всех шести опытах 0 GET, 0 захватов FileLock, 0 открытий на запись, переименований и удалений по событиям Python. Дерево файлов прежнее, lock на Windows остался длиной 0 байт. | Закрыто |
| Б3 · Диагностика state | Ручной pin `mine/pin` с произвольной уникальной меткой и несовпадающим именем Mine. Prepare/apply вернул failed и state_untrusted, CLI с `--diff` вернул 1. В CommitResult.issues, stderr и scheduled-update.log сохранилась причина invalid variant без метки. Preview и stdout также чисты. Пара неизменна, маркера восстановления нет. | Закрыто |
| Б4 · Восстановление | После записи config при записи state внесён байт `{` и вызван StateError. Получены recovery_required и одна копия integrity=ok. check_recovery, update и backup (оба CLI 1) и отказ prepare_restore указывают на блокировку, ручную проверку и `restore --list`. Список доступен (0), именованный restore с `--yes` отклонён (1) до записи. Пара, активный маркер, копия и манифест побайтно прежние. | Закрыто |

**Положительные контроли.** При конфликте Auto/auto настоящий генератор записал `Provider: auto (openrouter) 2` и штатный `Provider: Auto (OpenRouter)` в обычном режиме и с High. Оба CLI вернули 0, оба валидатора приняли результаты. С отдельным обычным TOML и с синтетической версией `<arguments>` все три пути Б2 дали applied=True и изменили config, сохранив TOML. Для Б4 с корректным текущим state и активным маркером именованный restore вернул 0, восстановил исходные байты config и отсутствие state, снял маркер.

**Ограничения.** Выводы A32.2 по D1–D7 и F2.1 сохранены с учётом закрытия Б1–Б4. При недостоверном state по-прежнему нужна ручная проверка. Структурно точную имитацию допустимого state нельзя отличить от подлинного. Общий аудит и прежние наборы сверх K не повторялись. S09 не начат.
