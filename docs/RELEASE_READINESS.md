# Предрелизная проверка готовности — opencode-provider-sync 0.1.0

> Исторический документ этапа 0.1.0. Актуальный статус публикации v0.2.0 см. в
> `docs/V0.2.0_RELEASE_REPORT.md`, протоколах `docs/tests/` и в разделах ниже по истории проекта.

Дата проверки: 2026-12-16.

## 0. Итоговый вердикт

**Условный GO для Windows 11 + OpenCode CLI 2.2.6 по результатам локального тестирования;
NO-GO для немедленной публичной публикации v0.1.0 до выполнения двух условий:**

1. фактического прогона GitHub Actions CI на Windows/Linux/macOS и Python 3.10–3.13
   (локально доступен только Windows 11 / Python 3.12; push в рамках этой задачи не выполнялся);
2. ручного smoke-теста в **OpenCode Desktop** по чек-листу из раздела 9 (автоматически проверен
   только OpenCode CLI 2.2.6 и совместимый формат конфигурации).

Блокирующих дефектов P0 не обнаружено. Все подтверждённые дефекты P1/P2 исправлены, на каждый
добавлен регрессионный тест; локальный набор тестов, статический анализ, сборка wheel и
интеграционный сценарий с реальным публичным OpenRouter API проходят.

## 1. Проверяемый Git commit и состояние репозитория

- Исходный commit до тестирования: `4edfd94` (`Initial release 0.1.0: safe OpenRouter provider
  variants for OpenCode 2.2.6+`), он же остаётся на `origin/master`.
- Commit с основными исправлениями и регрессионными тестами:
  **`d405131`** (`fix: resolve pre-release defects and expand regression coverage`).
- Финальный проверенный commit кода и тестов:
  **`6fde308`** (`fix: make mypy tomli fallback independent of installed packages`); он включает
  `d405131` и исправление воспроизводимости mypy (дефект D7).
- Настоящий отчёт обновлён следующим локальным docs-only коммитом поверх `6fde308`.
- Push, Git-тег, GitHub Release и публикация пакета **не выполнялись**.
- Рабочая конфигурация пользователя `C:\Users\...\ .config\opencode\opencode.jsonc` и реальные
  задачи Планировщика не изменялись. Все проверки конфигурации выполнялись во временных каталогах
  с изолированными `USERPROFILE`/`HOME`/`XDG_*`/`OPENCODE_PROVIDER_SYNC_HOME`.

## 2. Окружение тестирования

| Компонент | Значение |
| --- | --- |
| ОС | Windows 11 x64 |
| Python (локально) | 3.12.10 (в окружении установлен только Python 3.12; 3.10/3.11/3.13 не проверялись локально) |
| OpenCode CLI | v2.2.6 (установлен глобально через npm) |
| Shell / PowerShell | Windows PowerShell 5.1, PowerShell 7 (интерактивная оболочка), Git Bash (только `bash -n` и `--help`) |
| Git | 2.54.0.windows.1 |
| Виртуальное окружение | `.venv` в корне проекта (editable install `.[dev]`) |
| Инструменты проверки | pytest 9.2.0, ruff 0.17.7, mypy 2.4.1, build 1.6.1, coverage (локально для аудита), pip-audit (локально для аудита) |
| Основной целевой сценарий | OpenCode 2.2.6, формат `providers.openrouter.models.<model>.variants`, OpenRouter public API без API-ключа |

## 3. Этап 1. Базовые проверки (исходное состояние до исправлений)

| Проверка | Результат |
| --- | --- |
| `git status -sb` | чисто, `master...origin/master` на `4edfd94`, тегов нет |
| `pytest -q` | **225 passed, 1 skipped, 0 failed** (пропущен opt-in integration-тест) |
| `ruff check src tests` | All checks passed |
| `ruff format --check src tests` | 34 files already formatted |
| `mypy src` | Success: no issues found in 19 source files |
| Проверка `.github/workflows/ci.yml` | YAML валиден (PyYAML): jobs `test`, `integration`, `build`, `dependency-audit`; matrix Windows/Linux/macOS × Python 3.10–3.13; `permissions: contents: read`; сторонние actions — только `actions/checkout@v4`, `actions/setup-python@v5` |

Замечание: `AGENTS.md`, `README.md`, `README.ru.md`, `SECURITY.md`, `IMPLEMENTATION_PLAN.md`,
`PROGRESS.md` изучены; расхождений, требующих исправления документации, по итогам проверок не
выявлено (см. раздел 6).

## 4. Этап 2. Полнота тестового покрытия

Добавлено **27 локальных тестов** и **1 опциональный интеграционный тест** (всего в наборе 254
теста: 252 локальных + 2 интеграционных). Итоговое покрытие строк (coverage.py, только как
локальный инструмент аудита, не зависимость проекта): **89%** (3896 statements, 416 missed).

Добавленные/расширенные сценарии:

- **Идемпотентность**: проверка неизменности байтов, `mtime_ns`, state-файла (байты и mtime) и
  состава каталога резервных копий при повторном `update`; то же в реальном интеграционном
  прогоне.
- **Пользовательская конфигурация**: полный `update` на файле с UTF-8 BOM, CRLF, комментариями,
  trailing commas, `{env:...}`-ссылками, сторонними провайдерами, MCP, агентами и
  пользовательским reasoning-вариантом; проверка сохранения после записи и в резервной копии.
- **JSONC/редактор**: вставка вариантов в пустой массив с комментарием; вставка в однострочный
  объект с существующими полями.
- **Владение и state**: удалённая пользователем модель не воссоздаётся из state; повреждённый
  state-файл не приводит к перезаписи; восстановление резервной копии восстанавливает
  соответствующий ownership state (и удаляет state для копии, созданной до первого обновления).
- **Транзакции и сбои**: сбой создания резервной копии до записи; сбой сохранения state для
  существующего и для нового файла (откат/удаление созданного файла); конфликт внешнего
  изменения; повторные попытки `os.replace`.
- **Конкурентный доступ**: блокировка вторым процессом (реальный дочерний процесс Python держит
  `FileLock`, родитель получает `LockError`), освобождение после завершения процесса.
- **Резервные копии**: изоляция резервных копий разных целей при общем пользовательском
  `backups.dir` (list/resolve/prune/CLI restore); `backup --dry-run` ничего не пишет;
  восстановление state; повреждённые манифесты.
- **Кэш и сеть**: запись кэша для другого `model_id` отклоняется (online refetch / offline miss);
  HTTP 408; разбор `Retry-After` (число/HTTP-date/мусор); offline со свежим кэшем в CLI.
- **Безопасность**: отдельный `tests/test_security.py` (см. раздел 5).
- **Скрипты**: `tests/test_scripts.py` — синтаксис `install.sh`/`uninstall.sh` через `bash -n`,
  парсинг PowerShell-скриптов, регрессия `uninstall.ps1` при отсутствии задачи планировщика
  (Windows-only).
- **Интеграция**: `test_live_full_cli_sequence` — полная последовательность на реальном API.

Проверенные обязательные категории из задания: сохранение конфигурации, идемпотентность,
совместимость с форматом OpenCode 2.2.6, JSONC/комментарии/BOM/окончания строк, транзакции,
конфликты доступа, backup/restore, повреждённые state/кэш, HTTP 404/429/500/тайм-ауты/неполные
ответы, offline, планировщик (моки + PowerShell regression; реальная установка задач не
выполнялась).

## 5. Этап 3. Проверка безопасности

Использовались только синтетические секреты (`sk-or-v1-SYNTHETIC...`, `CONFIG-CONTENT-SENTINEL...`).
Собственная система авторизации OpenRouter не вводилась.

| Проверка | Метод / тест | Результат |
| --- | --- | --- |
| Отсутствие передачи API-ключей и содержимого конфигурации по сети | `test_security.py::test_update_cli_sends_no_secrets_or_config_content_and_preserves_env_refs` — реальный `OpenRouterClient` с перехватом запросов, синтетическая конфигурация с секретами, `OPENROUTER_API_KEY`/`ACME_API_KEY` в окружении | В запросе только `GET https://openrouter.ai/api/v1/models/<model>/endpoints`, `data is None`, заголовки только `Accept`/`User-Agent`; ни URL, ни заголовки не содержат секретов/содержимого конфигурации |
| Отсутствие `Authorization` | `test_security.py::test_models_request_has_no_authorization_and_only_official_host`, `test_api.py::test_endpoints_fetch_headers_no_auth_and_normalization`, live `test_update_cli...` | Заголовок отсутствует; набор заголовков ровно `accept`, `user-agent`; API-ключи не читаются и не отправляются |
| HTTPS, хост, редиректы | `test_security.py::test_default_opener_enables_tls_verification_and_redirect_restriction`, `test_api.py::test_redirect_host_restriction`, `test_model_id_validation_and_urls` | `HTTPSHandler` с `ssl.create_default_context()`: `CERT_REQUIRED`, `check_hostname=True`; редиректы на http/чужой хост/чужой порт/с credentials отклоняются; URL-путь экранируется, id модели валидируется |
| Отсутствие секретов в stdout/stderr/логах/diff/исключениях | `test_security.py` (stdout/stderr/log-файл/diff), `test_redaction.py`, `test_sync.py::test_dry_run_diff_redacts_secrets`, `test_cli_error_output_redacts_synthetic_secret_patterns` | Синтетические секреты отсутствуют в выводе, логах и diff; токены (`sk-...`, `sk-or-v1-...`, `Bearer ...`) и присваивания `password: ...`/`token=...` в комментариях/тексте редактируются; конфигурация не попадает в сообщения ошибок |
| Сохранение ссылок на переменные окружения | `test_security.py`, `test_sync.py::test_full_update_preserves_utf8_bom_crlf_comments_and_env_refs` | Ссылки `{env:...}` сохраняются дословно; литеральные секреты сторонних настроек в конфигурации не изменяются (общий механизм сохраняет любые строковые значения без подстановки) |
| Безопасность резервных копий | `test_security.py` (путь вне проекта, манифест без секретов), `test_transaction_backup.py` (права 0600/0700 проверяются только на POSIX), `SECURITY.md`/`README` | Копии лежат в приватном пользовательском каталоге вне проекта; манифест не содержит секретов; сама копия по документации может содержать секреты; на Windows POSIX-права не применимы/не проверялись |
| Зависимости | локальный `pip-audit -r requirements-audit.txt` | `No known vulnerabilities found` (единственная внешняя runtime-зависимость — `tomli` для Python 3.10) |

Вывод: по проверенным свойствам безопасность соответствует `SECURITY.md`; критичных утечек не
выявлено. Ограничения: реальный сетевой трафик проверялся через перехват запросов на уровне
`urllib` (fake opener) и реальные публичные GET-запросы без ключа; анализ трафика на проводе/через
прокси не выполнялся, но код не имеет иных сетевых клиентов и не читает API-ключи.

## 6. Этап 4. Интеграционное тестирование (реальный OpenRouter API, без API-ключа)

Выполнено в двух видах: pytest-тест `tests/test_integration_openrouter.py::test_live_full_cli_sequence`
и независимый запуск установленного `.venv\Scripts\opencode-provider-sync.exe` в отдельном
временном каталоге с изолированным окружением.

Последовательность и фактические результаты:

1. Синтетическая конфигурация, приближенная к реальной: комментарии, `model:
   "openrouter/deepseek/deepseek-v4.1-flash-1214"`, сторонний провайдер `acme` с
   `{env:ACME_API_KEY}`, MCP-серверы, агент `reviewer`, `providers.openrouter.settings.apiKey:
   "{env:OPENROUTER_API_KEY}"`, пользовательский reasoning-вариант `high`.
2. `discover --json` — rc 0, конфигурация найдена.
3. `validate` — rc 0, конфигурация валидна.
4. `update --dry-run --diff` — rc 0, diff содержит `Provider: ...`, конфигурация не изменилась,
   state-файл не создан, каталог резервных копий не создан.
5. `update --yes` — rc 0, конфигурация обновлена; сгенерировано 42 варианта (40 провайдеров +
   пользовательский `high` + `Provider: Auto (OpenRouter)`); `validate` — rc 0.
6. Повторный `update --yes` — rc 0, выведено `No changes: configuration is already up to date.`;
   байты конфигурации, `mtime_ns` конфигурации, байты и `mtime_ns` state-файла, состав и размеры
   файлов резервных копий **не изменились**.
7. `backup` — rc 0, создана ручная резервная копия обновлённой конфигурации; `backup --list`
   показывает копии; `restore --latest --dry-run --diff` не изменяет файлы.
8. `restore <pre-update> --dry-run --diff` — rc 0, предпросмотр без записи.
9. `restore <pre-update> --yes` — rc 0, восстановлена исходная конфигурация, state-файл удалён
   (копия была снята до первого обновления); `validate` — rc 0.
10. `restore <manual> --yes` — rc 0, восстановлены обновлённая конфигурация и совпадающий
    state-файл (байты совпали со снятыми до восстановления); `validate` — rc 0.
11. Синтетические секреты не появились в выводе; пользовательские комментарии, `{env:...}`-ссылки,
    `"keep-me"`, `high` и агент `reviewer` сохранены.

Дополнительно:

- `OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1 pytest tests/test_integration_openrouter.py -q`:
  **2 passed** (`test_live_models_and_endpoints_parse`, `test_live_full_cli_sequence`).
- Проверка установленным **OpenCode CLI v2.2.6** (`opencode --standalone debug config` в
  изолированном HOME/XDG): rc 0, конфигурация загружена, модель
  `deepseek/deepseek-v4.1-flash-1214` содержит 42 варианта, включая `high` и
  `Provider: Auto (OpenRouter)`; у управляемого варианта тело
  `{"provider": {"only": ["stepfun/fp8"], "allow_fallbacks": false}}`. Это подтверждает
  совместимость формата с OpenCode 2.2.6 (CLI); GUI OpenCode Desktop не проверялся.
- Пользовательская конфигурация не затрагивалась: все запуски выполнялись в
  `%TEMP%\ocps-release-e2e` и временных каталогах pytest.

## 7. Этап 5. Найденные и исправленные дефекты

| ID | Класс | Дефект | Исправление | Регрессионный тест |
| --- | --- | --- | --- | --- |
| D1 | P2 | Модель, удалённая пользователем из конфигурации OpenCode, но остающаяся в state-файле, повторно добавлялась в конфигурацию при следующем `update` (нарушение режима «только настроенные модели») | `sync._select_models` больше не добавляет модели только из `state.models`; учитываются только фактически настроенные модели/ссылки | `tests/test_sync.py::test_removed_model_entry_is_not_recreated_from_state` |
| D2 | P1 | При общем пользовательском `backups.dir` для нескольких конфигураций `BackupManager` смешивал копии: `list/resolve/restore/prune` могли выбрать или удалить копию другой цели | Добавлен фильтр по `target_path` в `BackupManager`; CLI и sync передают целевую конфигурацию | `tests/test_transaction_backup.py::test_backup_manager_filters_by_target_in_shared_directory`, `tests/test_cli.py::test_shared_custom_backup_directory_is_isolated_per_target` |
| D3 | P2 | `opencode-provider-sync backup --dry-run` игнорировал `--dry-run` и создавал реальную резервную копию (нарушение контракта «dry-run ничего не пишет») | В `cmd_backup` добавлена ветка dry-run без записи с информативным сообщением | `tests/test_cli.py::test_backup_dry_run_writes_nothing` |
| D4 | P1 | `scripts/uninstall.ps1` завершался с ошибкой на Windows PowerShell 5.1, если задача планировщика отсутствует (а она по умолчанию не устанавливается): `schtasks.exe /Query` с `2>$null` и `$ErrorActionPreference='Stop'` давал завершающую NativeCommandError | Временное переключение `ErrorActionPreference` на `Continue` вокруг `schtasks.exe` с `*>`-подавлением и `try/finally`; аналогичная защита добавлена для проб кандидатов Python в `scripts/install.ps1` | `tests/test_scripts.py::test_uninstall_ps1_succeeds_when_scheduled_task_is_missing` (Windows-only); ручная проверка `install.ps1 -NoSchedule -NoPath` + `uninstall.ps1 -RemoveData -Yes` во временном `LOCALAPPDATA` |
| D5 | P2 | Кэш endpoints с чужим `model_id` (повреждённая/подменённая запись при совпадающем ключе) мог быть принят как данные запрошенной модели | Перед использованием кэша проверяется `model_id`; при несовпадении запись игнорируется (online refetch, offline miss) | `tests/test_api.py::test_cache_entry_for_another_model_is_rejected` |
| D6 | P2 | Редактирование секретов в diff/логах покрывало JSON-пары и известные токен-паттерны, но не текстовые/комментарные присваивания вида `// password: ...`, `token=...` | Добавлен консервативный шаблон для plain-text присваиваний секретов | `tests/test_redaction.py` (дополнены проверки plain-text и комментариев) |
| D7 | P1 | Конфигурация mypy зависела от наличия `tomli` в окружении: на Python 3.10 `tomli` устанавливается как runtime-зависимость, и `# type: ignore[import-not-found]` становился «unused» (CI static check падал бы); на Python 3.12 без `tomli` игнор был нужен | Удалён `type: ignore` у `import tomli as tomllib`, добавлен `[[tool.mypy.overrides]]` для `tomli` с `ignore_missing_imports = true`; проверено с установленным `tomli` и без него | `tests/test_examples.py::test_mypy_tomli_fallback_configuration_is_environment_independent` |

P0-дефектов не выявлено. Открытых P1/P2-дефектов на момент отчёта нет. Дефект D2 относится к
нестандартной настройке (`backups.dir`), D3 — к команде `backup` с общим флагом `--dry-run`, D4 —
к Windows-установщику без установленного расписания; все исправления минимальны и не меняют
архитектуру.

## 8. Итоговые результаты тестирования и сборки

| Проверка | Результат |
| --- | --- |
| `pytest -q` (финально, без opt-in integration) | **252 passed, 2 skipped, 0 failed** |
| `OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION=1 pytest -q` (финально) | **254 passed, 0 skipped, 0 failed** (включая 2 интеграционных теста с реальным API) |
| Исходный прогон до исправлений | 225 passed, 1 skipped, 0 failed |
| `ruff check src tests` | All checks passed |
| `ruff format --check src tests` | 36 files already formatted |
| `mypy src` | Success: no issues found in 19 source files |
| `python -m build` | Успешно: `opencode_provider_sync-0.1.0.tar.gz` и `opencode_provider_sync-0.1.0-py3-none-any.whl` |
| Установка wheel в чистый venv | pip install rc 0; `opencode-provider-sync --version` → `0.1.0`; `--help` работает |
| `pip-audit -r requirements-audit.txt` (локально) | No known vulnerabilities found |
| `tests/test_scripts.py` | 3 passed (`bash -n` для install.sh/uninstall.sh; парсинг PowerShell-скриптов; регрессия `uninstall.ps1`); `--help` shell-скриптов проверен вручную в Git Bash |
| Реальный CLI e2e (временный каталог) | все проверки `true`; OpenCode 2.2.6 `debug config` rc 0 |

Тесты, которые **не выполнялись**:

- GitHub Actions CI (workflow только проверен на корректность YAML; фактический запуск требует
  push/запуска Actions и не выполнялся);
- тесты на Linux, macOS, Python 3.10, 3.11, 3.13 (локально только Windows 11 / Python 3.12;
  соответствующие ветки кода и CI-матрица подготовлены, но фактический прогон не выполнялся);
- реальная установка/удаление задачи Windows Task Scheduler, cron и launchd (только unit/CLI
  тесты с моками, `--dry-run`, проверка синтаксиса и PowerShell regression с подменённой
  `schtasks.exe`; реальные задачи не создавались и не удалялись);
- полный запуск `scripts/install.sh` и `scripts/uninstall.sh` (только `bash -n` и `--help` в
  Git Bash; `install.ps1` проверен в изолированном временном `LOCALAPPDATA` с `-NoPath
  -NoSchedule`, `uninstall.ps1` — с `-RemoveData -Yes`, без добавления в PATH и без расписания);
- реальные POSIX-права `0700/0600` (проверяются тестами только при запуске на POSIX);
- ручное тестирование GUI OpenCode Desktop.

## 9. Оставшиеся риски и сценарии для ручного тестирования OpenCode Desktop

### Оставшиеся риски

1. **Непроверенные платформы/версии Python**: Linux/macOS и Python 3.10/3.11/3.13 не запускались
   локально; до релиза необходим фактический прогон CI (или ручной прогон на этих платформах).
2. **Task Scheduler / cron / launchd**: реальное создание задачи, её запуск от текущего
   пользователя при входе в систему, кавычки в длинных путях с пробелами/кириллицей и удаление
   через реальный планировщик не проверялись. Риск: особенности локализованного `schtasks.exe`,
   ограничение длины `/TR`, поведение `.cmd`-обёртки в Task Scheduler.
3. **OpenCode Desktop**: проверен только OpenCode CLI 2.2.6 (`debug config`) и ранее (на этапе
   аудита) перехват запроса CLI; GUI Desktop не запускался.
4. **Символические ссылки/hardlinks/ACL**: при атомарной замене symlink-конфигурации на POSIX
   `os.replace` может заменить саму ссылку, а не целевой файл; сценарий не тестировался.
5. **Пользовательское имя задачи планировщика**: `uninstall.ps1` удаляет задачу с именем по
   умолчанию `OpenCodeProviderSync`; если пользователь вручную задал другое `schedule.task_name`,
   для удаления нужно использовать `opencode-provider-sync uninstall-schedule --task-name ...`.
6. **Живой API**: интеграционные тесты зависят от доступности OpenRouter и существования модели
   `deepseek/deepseek-v4.1-flash-1214`; при изменении каталога потребуется актуализация тестовой
   модели. Данные о ценах/провайдерах меняются во времени.
7. **Локальный кэш/state**: защита рассчитана на повреждённые данные и случайные конфликты, но не
   на злонамеренного локального пользователя с правами записи в профиль (он и так контролирует
   конфигурацию и резервные копии).

### Чек-лист ручного тестирования OpenCode Desktop

Выполнять на тестовом профиле/копии конфигурации (не на рабочей конфигурации):

1. Запустить OpenCode Desktop с конфигурацией после `update --dry-run --diff` / `update --yes`;
   убедиться, что конфигурация загружается без ошибок валидации и сторонние провайдеры, MCP,
   агенты, плагины и `disabled_providers`/`enabled_providers` отображаются как раньше.
2. Выбрать модель OpenRouter с несколькими провайдерами; открыть селектор вариантов (variant
   dropdown): должны отображаться `Provider: <Имя>`, `Provider: Auto (OpenRouter)` и встроенные
   reasoning-варианты (`low`/`high`/`max` — если поддерживаются моделью).
3. Выбрать конкретный `Provider: ...` и отправить запрос; убедиться (по логам OpenRouter/шлюза),
   что запрос ушёл только выбранному endpoint'у (`only`, `allow_fallbacks: false`); проверить
   поведение при `routing.allow_fallbacks = true`.
4. Переключаться между reasoning-вариантом (`high`) и provider-вариантом; убедиться, что
   reasoning-настройки не теряются и передаются в запросе.
5. Проверить длинный список вариантов (модель с 40+ endpoint'ами): прокрутку, читаемость и
   отсутствие обрезания пунктов в Desktop UI; проверить метки с пробелами, двоеточием и
   дублирующимися именами провайдеров (суффикс с тегом).
6. Проверить обновление конфигурации инструментом при запущенном OpenCode Desktop: перезагрузку
   конфигурации/необходимость перезапуска, отсутствие падений и блокировок файла; что инструмент
   не завершает процессы OpenCode.
7. Проверить восстановление резервной копии при запущенном/остановленном Desktop и
   необходимость перезапуска после restore.
8. Проверить конфигурацию с путём профиля Windows, содержащим кириллицу и пробелы; при
   необходимости — файл с UTF-8 BOM/CRLF.
9. Проверить отображение в Desktop после удаления модели из конфигурации и повторного `update`
   (модель не должна возвращаться) и после конфликта имён с пользовательским вариантом.
10. При установленном расписании: проверить задачу в Task Scheduler, её ручной запуск, лог
    `scheduled-update.log`, отсутствие интерактивных запросов и корректное завершение при
    выключенном/недоступном сетевом API (варианты должны сохраняться).

## 10. Условия перехода к публикации v0.1.0

1. Запушить проверенные коммиты (после отдельного разрешения) и дождаться успешного завершения
   всех job'ов GitHub Actions CI на Windows/Linux/macOS и Python 3.10–3.13 (включая build,
   dependency-audit и, при необходимости, integration job).
2. Пройти чек-лист OpenCode Desktop из раздела 9 на Windows 11.
3. При необходимости — отдельно проверить реальную установку/удаление расписания на тестовой
   машине (Task Scheduler; cron/launchd на Linux/macOS).
4. После выполнения этих условий вердикт можно считать **GO** для публикации v0.1.0.
