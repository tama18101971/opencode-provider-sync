# Задания для DeepSeek V4.1 Flash · OpenCode Provider Sync 0.3.0

Карточки S01–S28 служат источником заданий. Статус смотри в [журнале](GUI_PROGRESS.md),
зависимости и критерии — в [утверждённом плане](GUI_IMPLEMENTATION_PLAN.md).
Решения В1 и В2 утверждены, обязательны [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests).
Пути отсчитываются от корня проекта. Модули без каталога и `gui/` относятся к `src/opencode_provider_sync/`.

## Передача через Skill Orchestrator

Codex проверяет HEAD, Git status, staged/unstaged diff, новые файлы, [правила проекта](../AGENTS.md)
и предыдущую приёмку. Начатый этап сначала сверяет с отчётом и файлами. После S13 предусмотрена
ручная проверка обзора в изолированном профиле без записи. После S17, S24, S27 и S28 остановиться
для независимых проверок C, D, E и F соответственно. При открытом P0 зависимые этапы заблокированы.

Один вызов — одна карточка, один исполнитель, одна приёмка. Запускать только по явной команде.
Пример входа для `init` после приёмки S13 и проверки модели через `check`:

```json
{
  "command": "$orchestrator provider=openrouter model=deepseek/deepseek-v4.1-flash-1214 effort=high iterations=3 -- Выполни только S14 по docs/GUI_TASKS.md",
  "task_type": "implementation",
  "stages": [{
    "tasks": [
      "Применяй раздел «Правила исполнителя» из docs/GUI_TASKS.md. Прочти только карточку S14 из этого файла и указанные в ней материалы. Реализуй S14 и тесты в пределах scope. Черновик не пишет TOML на диск.",
      "Проверь T1–T2 и остальные сценарии S14. Выполни в G python -m pytest -q tests/gui/test_draft.py tests/test_cli_contracts.py tests/test_settings.py tests/test_overrides.py, затем K и G по §9 с уточнениями из правил исполнителя. Обнови журнал и применимые документы. Отчитайся и остановись до S15."
    ],
    "scope": [
      "src/opencode_provider_sync/gui/draft.py", "tests/gui/test_draft.py",
      "src/opencode_provider_sync/settings.py", "src/opencode_provider_sync/gui/window.py",
      "docs/GUI_PROGRESS.md", "CHANGELOG.md", "PROGRESS.md"
    ]
  }]
}
```

Для нового запуска используй исходную команду пользователя. В `tasks` передай правила ниже,
только текущую карточку, критерии и команды. В `scope` перечисли создаваемые и изменяемые
файлы карточки и применимые документы §9. Разверни сокращения и маски в точные пути с `/`.
При изменении публичного CLI/TOML включи обе README и `examples/config.toml`.
Не расширяй область до всего проекта. Разрешение на запись не ограничивает чтение.
Перед запуском проверь весь состав копии, включая новые файлы и разрешённые каталоги инструментов.
Внешняя копия исключает Git, AGENTS.md и .venv. На S28 проверку и возможную правку AGENTS.md
разбери отдельно с владельцем, без обхода изоляции.

Для одного этапа `init` возвращает ID, отдельный Markdown-план не создаётся.
Сохрани ID для `status`, `run`, `diff`, `fix` и `accept`. Не передавай этот файл как `plan=`.
Codex сверяет отчёт с diff, новыми файлами и свидетельствами запуска тестов, закрывает
недоступные проверки в изоляции до приёмки и после переноса проверяет Git diff и status.
Записывай фактические метрики и ограничения. Коммит, push и публикация требуют отдельного разрешения.

### Правила исполнителя

- Работай только в копии над одной указанной карточкой. Git и AGENTS.md проверяет Codex.
  Не запускай других агентов, не меняй служебные данные кроме отметок штатного чек-листа,
  чужие правки, спецификацию, план и исторические аудиты. Без Git-операций, публикации и прошивки.
- Python 3.10+, типизация, pathlib, Ruff 100, только согласованные зависимости. Сохрани MIT,
  совместимость CLI и версию 0.2.0 до S28. Не применяй eval/exec и регулярные выражения для JSONC.
  Неизвестное владение считай пользовательским. Ошибки, пустые или неполные ответы и устаревший
  кеш не должны приводить к автоматическому удалению вариантов.
- Только временный профиль до импорта приложения, mock API и Scheduler. Не читай ключи,
  не обращайся к сети, реальным конфигам, состоянию и задачам ОС. Все проверки безопасности покрой тестами.
- Выполни целевые тесты и §9 в доступных изолированных окружениях. Убедись, что импортируется
  именно текущая копия из `src`. В G используй Qt offscreen и два отдельных запуска
  `python -m mypy src` и `python -m mypy src/opencode_provider_sync/gui`. Блок B только по карточке.
  Не устанавливай зависимости самостоятельно. Недоступные проверки отметь skipped с причиной.
  При ошибках или нехватке разрешённых файлов сообщи о блокировке. В отчёте укажи изменения,
  команды, passed/failed/skipped/deselected, доказательства приёмки и риски. Не начинай следующую карточку.

<a id="s01"></a>
## S01 · Контракты CLI и изоляция

Выполни только S01 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §1, 2, 9](GUI_SPEC.md), [карточку S01](GUI_IMPLEMENTATION_PLAN.md#s01), [контракт §1](GUI_IMPLEMENTATION_PLAN.md#core), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимостей от других этапов нет. Утверждён план, доступен dev venv. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`cli.py`](../src/opencode_provider_sync/cli.py), [`__main__.py`](../src/opencode_provider_sync/__main__.py), [`tests/conftest.py`](../tests/conftest.py), [`tests/test_cli.py`](../tests/test_cli.py), [`tests/test_scripts.py`](../tests/test_scripts.py), [`scripts/uninstall.ps1`](../scripts/uninstall.ps1).
- Создай `tests/test_cli_contracts.py`. Меняй только [`tests/conftest.py`](../tests/conftest.py), [`tests/test_scripts.py`](../tests/test_scripts.py) и общие документы по §9.
- Зафиксировать parser, значения по умолчанию, обе позиции общих флагов, stdout/stderr, JSON, TTY, exit и dry-run. Очистить наследованное окружение, сделать тесты uninstall безопасными для PATH, запретить незамоканную сеть и запуск ОС-планировщика.
- Соблюдай контракт «Старые argv и результат 0/1/2/130 остаются контрольным образцом». Не менять код программы. Если PATH невозможно изолировать обычным mock, проверять тестовую копию скрипта с подменённым доступом к окружению и проверкой замены.
- Проверь сценарии — все 10 команд, --version, --help, отсутствие Qt и записи, чужие переменные, подмены Windows. Основной риск — скрытый реальный запрос после переноса фабрики.
- Выполни K и `python -m pytest -q tests/test_cli_contracts.py tests/test_cli.py tests/test_scripts.py`. Приёмка — повторный запуск воспроизводим и не зависит от профиля.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s02"></a>
## S02 · Владение и безопасный rollback

Выполни только S02 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §2, 5, 9](GUI_SPEC.md), [карточку S02](GUI_IMPLEMENTATION_PLAN.md#s02), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S01. Есть старые fixtures schema 1. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`state.py:28–195`](../src/opencode_provider_sync/state.py#L28), [`sync.py:323–362 и 909–925`](../src/opencode_provider_sync/sync.py#L323), [`transaction.py`](../src/opencode_provider_sync/transaction.py), [`tests/test_state.py`](../tests/test_state.py).
- Создай `tests/test_write_races.py`. Меняй только [`state.py`](../src/opencode_provider_sync/state.py), [`sync.py`](../src/opencode_provider_sync/sync.py), [`transaction.py`](../src/opencode_provider_sync/transaction.py) и общие документы по §9.
- Требовать корректные schema, target, key/API и spec.id. Не присваивать варианты при смене modelID. Обновить проверку expected на каждой попытке replace. Сравнить written_bytes до любого rollback.
- Соблюдай контракт «Неизвестный владелец означает пользовательский объект. Внешняя запись имеет приоритет». Не менять target_id и формат валидного state, не удалять чужой новый файл.
- Проверь сценарии — пропущенный target, bool schema, alias, гонка при retry и state failure для старой и новой цели. Основной риск — регрессия чтения старого state.
- Выполни K и `python -m pytest -q tests/test_write_races.py tests/test_state.py tests/test_sync.py tests/test_transaction_backup.py`. Приёмка — ни один сценарий отказа не затирает внешнюю правку.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s03"></a>
## S03 · Достоверность метаданных и завершение генерации

Выполни только S03 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §3.3–3.5, 5](GUI_SPEC.md), [карточку S03](GUI_IMPLEMENTATION_PLAN.md#s03), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [В2](GUI_IMPLEMENTATION_PLAN.md#v2), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S02. Зафиксировано В2. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`api.py:389–529 и 600–799`](../src/opencode_provider_sync/api.py#L389), [`sync.py:304–532`](../src/opencode_provider_sync/sync.py#L304), [`variants.py:90–114`](../src/opencode_provider_sync/variants.py#L90), [`tests/test_api.py`](../tests/test_api.py), [`tests/test_sync.py`](../tests/test_sync.py).
- Создай `tests/test_metadata_safety.py`. Меняй только [`api.py`](../src/opencode_provider_sync/api.py), [`providers.py`](../src/opencode_provider_sync/providers.py), [`sync.py`](../src/opencode_provider_sync/sync.py), [`variants.py`](../src/opencode_provider_sync/variants.py) и общие документы по §9.
- Выполнить В2 по §3.2. Сохранить признаки неполноты и код причины fallback. Защитить от удаления и замены, включая смену tag при том же id. Не вводить эвристик размера списка. Зарезервировать место под числовой суффикс длинного id. Сохранить три тарифа кеша по §2.4 при нормализации и чтении старых и новых записей ApiCache.
- Соблюдай контракт «Сомнительная замена или удаление пропускает модель с сохранением state. Обычные варианты неизменны». Не считать отсутствие любого необязательного поля фатальным для списка. Не угадывать пропавший tag.
- Проверь сценарии — E1–E6 §8.1 в части S03, старый кеш и отсутствие нужной модели в каталоге, совпадение 80 символов с лимитом времени. Основной риск — неполнота без признака на стороне API. Проверить K01–K02 из §8.3 в части этапа.
- Выполни K и `python -m pytest -q tests/test_metadata_safety.py tests/test_cli.py tests/test_api.py tests/test_sync.py tests/test_providers.py tests/test_reasoning.py`. Приёмка — успешные соседние модели обрабатываются, коллизии конечны, старые 404-тесты зелёные по В2.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s04"></a>
## S04 · Безопасный diff и вывод

Выполни только S04 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §5, 6, 9](GUI_SPEC.md), [карточку S04](GUI_IMPLEMENTATION_PLAN.md#s04), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S02. Есть baseline CLI diff. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`logging_utils.py`](../src/opencode_provider_sync/logging_utils.py), [`jsonc.py`](../src/opencode_provider_sync/jsonc.py), [`sync.py:138–149`](../src/opencode_provider_sync/sync.py#L138), [`cli.py:934–969 и 1187–1188`](../src/opencode_provider_sync/cli.py#L934), [`tests/test_redaction.py`](../tests/test_redaction.py).
- Создай `tests/test_safe_output.py`. Меняй только [`logging_utils.py`](../src/opencode_provider_sync/logging_utils.py), [`sync.py`](../src/opencode_provider_sync/sync.py), [`cli.py`](../src/opencode_provider_sync/cli.py) и общие документы по §9.
- Построить AST-проекцию и маскирование §3.4. Выводить скрытые изменения сводно. Разделить безопасные DTO и секретные данные. Проверять опасные совпадения пути логов до открытия обработчика.
- Соблюдай контракт «make_redacted_diff сохраняет сигнатуру и полезные строки старого CLI». Не использовать regex для разбора JSONC и не создавать файл при просмотре.
- Проверь сценарии — маркеры в массиве, комментарии, nested headers, неизвестные поля, invalid JSONC, CR/LF, исключение, совпадение путей. Основной риск — утечка через контекст или исключение.
- Выполни K и `python -m pytest -q tests/test_safe_output.py tests/test_security.py tests/test_redaction.py tests/test_cli.py tests/test_sync.py`. Приёмка — маркеры отсутствуют во всех каналах, Provider и effort видны.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s05"></a>
## S05 · Сервисы чтения и конфигурация клиента

Выполни только S05 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §2, 3.1–3.3, 6](GUI_SPEC.md), [карточку S05](GUI_IMPLEMENTATION_PLAN.md#s05), [контракт §2](GUI_IMPLEMENTATION_PLAN.md#api), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S01, S03, S04. Проверены устаревшие и свежие данные. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`cli.py:262–334,436–483,569–635,934–1079`](../src/opencode_provider_sync/cli.py#L262), [`sync.py:168–301`](../src/opencode_provider_sync/sync.py#L168), [`discovery.py`](../src/opencode_provider_sync/discovery.py), [`tests/test_scheduled_log.py`](../tests/test_scheduled_log.py).
- Создай `services.py`, `tests/test_services.py`, `tests/test_cache_cost.py`. Меняй только [`api.py`](../src/opencode_provider_sync/api.py), [`cli.py`](../src/opencode_provider_sync/cli.py), [`sync.py`](../src/opencode_provider_sync/sync.py), [`tests/test_cli.py`](../tests/test_cli.py), [`tests/test_scheduled_log.py`](../tests/test_scheduled_log.py), `tests/test_security.py` при смене точки mock, `providers.py`, `settings.py`, `tests/test_cli_contracts.py` (только расширение списка допустимых сортировок), `examples/config.toml` и общие документы по §9.
- Выделить DTO и функции §2.1, общую сборку клиента и refresh, единый порядок override. Подключить CLI и sync. Сохранить формат вывода и обработку флагов. Реализовать update --refresh по §2.3 с обходом TTL и обновлением кеша только после успешной проверки. По §2.4 добавить доли чтения и записи, расчёт Decimal, сортировки cache_read/cache_write и CLI --cache-prices. Проверить совместимость старых TOML и JSON.
- Соблюдай контракт «listing=True только для списка, GUI и update используют реальные лимиты». Без Qt, вывода, записи при inspection и автообновления на старте.
- Проверь сценарии — один endpoint при min=2, aliases, legacy, reference, free_only, dry-run, no-cache, offline и refresh, mock status. Основной риск — двойной exclude и потеря monkeypatch. Дополнительно выполнить P01–P02 из §8.2 в части этапа. Проверить K03–K06 из §8.3 в части этапа.
- Выполни K и `python -m pytest -q tests/test_cache_cost.py tests/test_cli_contracts.py tests/test_services.py tests/test_cli.py tests/test_discovery.py tests/test_security.py tests/test_scheduled_log.py`. Приёмка — контрольный JSON совпал, список и update различаются только документированно. Ручной update по умолчанию сохраняет TTL.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s06"></a>
## S06 · Подготовка плана без записи

Выполни только S06 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §2, 5, 9](GUI_SPEC.md), [карточку S06](GUI_IMPLEMENTATION_PLAN.md#s06), [контракт §2](GUI_IMPLEMENTATION_PLAN.md#api), [В2](GUI_IMPLEMENTATION_PLAN.md#v2), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S05. Есть службы чтения и безопасный diff. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`sync.py:43–109,304–532,584–847`](../src/opencode_provider_sync/sync.py#L43), `services.py`, [`settings.py:946–972`](../src/opencode_provider_sync/settings.py#L946), [`tests/test_sync.py`](../tests/test_sync.py).
- Создай `tests/test_update_plan.py`. Меняй только [`sync.py`](../src/opencode_provider_sync/sync.py), `services.py`, [`settings.py`](../src/opencode_provider_sync/settings.py), [`errors.py`](../src/opencode_provider_sync/errors.py), [`cli.py`](../src/opencode_provider_sync/cli.py) и общие документы по §9.
- Вынести разбор байтов TOML, расчёт и ModelDelta из _run_update_locked. Ввести §2.2, отпечатки §3.1 и накопление Issue, включая предупреждения, ранее уходившие только в logger. Перевести dry-run и внутренний расчёт apply на один путь. Включить VariantDecision с причинами по §3.2, запретить подготовку по невалидному TOML. Включить refresh в UpdateOptions и расчёт §2.3. Пересчитывать выбор при смене цен и скидок. Включить доли и тарифы кеша в отпечаток плана. Проверить защиту В2 при потере цены, меняющей выбор по §2.4.
- Соблюдай контракт «prepare_update не пишет, не спрашивает, не печатает. run_update сохраняет сигнатуру и старый вывод». Не иметь двух реализаций _plan_model. Не хешировать сетевые timestamp и mutable repr.
- Проверь сценарии — T5 и E7–E8 §8.1 в части ядра, паритет, state-only, пустая область, 404, сбои одной модели, reorder, mismatch alias, изменение исходных списков, одинаковые данные с разным временем. Основной риск — изменяемые вложенные коллекции. Дополнительно выполнить P03 из §8.2 в части этапа. Проверить K07 из §8.3 в части этапа.
- Выполни K и `python -m pytest -q tests/test_update_plan.py tests/test_sync.py tests/test_cli.py tests/test_limits.py`. Приёмка — байты и counts воспроизводимы, dry-run не создаёт даже lock. Новые цены влияют на отбор через plan_selection.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s07"></a>
## S07 · Фиксация подтверждённого плана

Выполни только S07 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §2, 5, 9](GUI_SPEC.md), [карточку S07](GUI_IMPLEMENTATION_PLAN.md#s07), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [В2](GUI_IMPLEMENTATION_PLAN.md#v2), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S06. План повторяем на одинаковых входах. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`sync.py:541–584,855–928`](../src/opencode_provider_sync/sync.py#L541), [`transaction.py`](../src/opencode_provider_sync/transaction.py), [`state.py`](../src/opencode_provider_sync/state.py), [`backup.py`](../src/opencode_provider_sync/backup.py), `tests/test_write_races.py`.
- Создай `recovery.py`, `tests/test_update_commit.py`. Меняй только [`sync.py`](../src/opencode_provider_sync/sync.py), [`cli.py`](../src/opencode_provider_sync/cli.py), [`state.py`](../src/opencode_provider_sync/state.py), [`transaction.py`](../src/opencode_provider_sync/transaction.py), [`backup.py`](../src/opencode_provider_sync/backup.py), `tests/test_sync.py` при переносе точек подмены и общие документы по §9.
- Выделить внутренний commit для CLI и apply_update для GUI. Повторно проверить входы, ввести защиту пары и маркер §3.3, проверять backup. Ввести структурированный status вместо анализа строк. Выполнить проверку цен и порядка по §2.3, разделить изменение метаданных и изменение массива вариантов. Проверять изменение цены чтения или записи при повторном расчёте перед фиксацией по §2.4.
- Соблюдай контракт «Одно подтверждение, один commit, один lock цели. Никакого повторного GET у --yes». Не брать lock дважды. Не применять изменившийся план. Не нарушать старые внедрения StateStore.save.
- Проверь сценарии — E7 §8.1 при перепроверке, два процесса, изменение каждого входа, cache TTL, новые цены, изменённый state-only, ENOSPC, сбой после replace, аварийное прерывание между файлами, no-op. Основной риск — сбой post-write, взаимная блокировка. Дополнительно выполнить P03–P04 из §8.2 в части этапа. Проверить K07 из §8.3 в части этапа.
- Выполни K и `python -m pytest -q tests/test_update_commit.py tests/test_write_races.py tests/test_sync.py tests/test_scheduled_log.py`. Приёмка — все гонки дают stale/отказ либо согласованную пару. Внешние изменения сохранены. При неизменном массиве нет записи JSONC и новой копии.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s08"></a>
## S08 · Ручные копии и восстановление

Выполни только S08 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §5, 6, 9](GUI_SPEC.md), [карточку S08](GUI_IMPLEMENTATION_PLAN.md#s08), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S07. Работает протокол пары. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`cli.py:1082–1238`](../src/opencode_provider_sync/cli.py#L1082), [`backup.py`](../src/opencode_provider_sync/backup.py), `recovery.py`, [`tests/test_transaction_backup.py`](../tests/test_transaction_backup.py), [`tests/test_cli.py`](../tests/test_cli.py).
- Создай `tests/test_recovery.py`. Меняй только `recovery.py`, [`backup.py`](../src/opencode_provider_sync/backup.py), [`cli.py`](../src/opencode_provider_sync/cli.py), [`state.py`](../src/opencode_provider_sync/state.py) и общие документы по §9.
- Перенести операции §3.4. Проверять манифест, target и state до и под lock. Отложить prune, защитить ручное создание и общий каталог. Обеспечить восстановление после прерывания.
- Соблюдай контракт «PreparedRestore привязан к имени и версиям. CLI оставляет prompt, latest, list и no-op». Запрет произвольного пути, доверия base64 и смены выбранной копии после подтверждения.
- Проверь сценарии — keep=1, дубликат с новым state, corrupt, legacy, pre-restore, смена цели или копии, сбой удаления state, recovery_required. Основной риск — удаление нужной копии во время retention.
- Выполни K и `python -m pytest -q tests/test_recovery.py tests/test_transaction_backup.py tests/test_cli.py tests/test_update_commit.py`. Приёмка — повторный restore безопасен, при отказе есть согласованная пара или явный путь восстановления.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль A · Аудит записи, отказов, повреждённых данных, восстановления пары и совместимости CLI. Повторить гонки с конкурентной правкой.

<a id="s09"></a>
## S09 · Разрядность в ядре и CLI

Выполни только S09 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §3.4, 4, 9](GUI_SPEC.md), [карточку S09](GUI_IMPLEMENTATION_PLAN.md#s09), [контракт §4](GUI_IMPLEMENTATION_PLAN.md#quant), [В2](GUI_IMPLEMENTATION_PLAN.md#v2), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S05, S06, S07. Пройден контроль A. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`providers.py:174–231`](../src/opencode_provider_sync/providers.py#L174), [`settings.py:29–38,98–108,183–213,477–547,748–798`](../src/opencode_provider_sync/settings.py#L29), [`selection.py`](../src/opencode_provider_sync/selection.py), [`cli.py`](../src/opencode_provider_sync/cli.py), `services.py`.
- Создай `tests/test_quantization.py`, `tests/test_quantization_cli.py`. Меняй только [`providers.py`](../src/opencode_provider_sync/providers.py), [`settings.py`](../src/opencode_provider_sync/settings.py), [`selection.py`](../src/opencode_provider_sync/selection.py), [`cli.py`](../src/opencode_provider_sync/cli.py), `services.py`, [`sync.py`](../src/opencode_provider_sync/sync.py), [`examples/config.toml`](../examples/config.toml) и общие документы по §9.
- Выполнить §4 до раздела ручного выбора. Добавить оба поля в global/override, флаги, диагностику и подключение к плану.
- Соблюдай контракт «quantization_bits и два независимых предиката, CLI последним». Не менять точное сопоставление, старые defaults и sort.
- Проверь сценарии — E5 §8.1 для нового порога бит, вся таблица §4, обе команды, overrides, старый кеш, ошибочные значения и неизвестный формат при удалении. Основной риск — ошибочное объединение FP8/INT8.
- Выполни K и `python -m pytest -q tests/test_quantization.py tests/test_quantization_cli.py tests/test_providers.py tests/test_overrides.py tests/test_sync.py`. Приёмка — одинаковые filter_reasons на одинаковых effective, старые TOML дают прежний результат.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s10"></a>
## S10 · Точные списки endpoint

Выполни только S10 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §3.3, 4, 9](GUI_SPEC.md), [карточку S10](GUI_IMPLEMENTATION_PLAN.md#s10), [контракт §4](GUI_IMPLEMENTATION_PLAN.md#quant), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S09. Есть единый порядок наложений. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`providers.py:159–195`](../src/opencode_provider_sync/providers.py#L159), [`settings.py`](../src/opencode_provider_sync/settings.py), `services.py`, [`selection.py`](../src/opencode_provider_sync/selection.py), [`tests/test_limits.py`](../tests/test_limits.py).
- Создай `tests/test_endpoint_tags.py`. Меняй только [`settings.py`](../src/opencode_provider_sync/settings.py), [`providers.py`](../src/opencode_provider_sync/providers.py), [`selection.py`](../src/opencode_provider_sync/selection.py), [`cli.py`](../src/opencode_provider_sync/cli.py), `services.py`, [`sync.py`](../src/opencode_provider_sync/sync.py), [`examples/config.toml`](../examples/config.toml) и общие документы по §9.
- Реализовать ручной выбор §4, показ пропавших тегов и причин при исключениях. Проверить обе формы include_providers в примере, устранить двойное объявление в инструкции.
- Соблюдай контракт «Строгий tag, неизменный provider_matches, новые повторяемые флаги и TOML». Не обходить filters, min, favorites и max_variants.
- Проверь сценарии — a и a/q, имя другого endpoint равно a, разный регистр, пропавший, конфликт include/exclude, CLI и обе формы override. Основной риск — версия 0.2.0 отклонит новые TOML-ключи.
- Выполни K и `python -m pytest -q tests/test_endpoint_tags.py tests/test_limits.py tests/test_cli.py tests/test_overrides.py`. Приёмка — фактически выбраны только допустимые теги, прежние шаблоны работают.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль B · Сравнить CLI и ядро для старых TOML, overrides, точных тегов и всей матрицы разрядности. Проверить последствия удаления.

<a id="s11"></a>
## S11 · Опциональный вход и оболочка Qt

Выполни только S11 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §1–3, 7](GUI_SPEC.md), [карточку S11](GUI_IMPLEMENTATION_PLAN.md#s11), [контракт §1](GUI_IMPLEMENTATION_PLAN.md#core), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S10. Контроль B, отдельный GUI venv. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`pyproject.toml`](../pyproject.toml), [`__init__.py`](../src/opencode_provider_sync/__init__.py), [`__main__.py`](../src/opencode_provider_sync/__main__.py), [`.github/workflows/ci.yml`](../.github/workflows/ci.yml), [`tests/test_examples.py`](../tests/test_examples.py).
- Создай `gui_entry.py`, `gui/__init__.py`, `gui/app.py`, `gui/window.py`, `gui/i18n.py`, `tests/gui/conftest.py`, `tests/gui/test_gui_shell.py`, `tests/test_gui_entry.py`. Меняй только [`pyproject.toml`](../pyproject.toml), [`.github/workflows/ci.yml`](../.github/workflows/ci.yml) и общие документы по §9.
- Ввести gui/gui-test extras, ленивую точку входа §7, CLI/GUI проверки mypy и тестов, Qt fixtures и окно с навигацией, Session и tr. Недоступные действия пока скрыть.
- Соблюдай контракт «main() -> int, отсутствие extra диагностируется без аварии». Не менять обязательные зависимости. Не создавать пользовательские файлы при старте.
- Проверь сценарии — CLI без extras, отсутствие Qt в sys.modules, запуск и закрытие offscreen без записи, отсутствие stderr. Основной риск — случайный импорт Qt в CLI.
- Выполни K + G и `python -m pytest -q tests/test_gui_entry.py tests/gui/test_gui_shell.py`. Приёмка — оба venv проходят проверки, каркас запускается.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s12"></a>
## S12 · Фон, прогресс и отмена

Выполни только S12 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §2, 5, 9](GUI_SPEC.md), [карточку S12](GUI_IMPLEMENTATION_PLAN.md#s12), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S11, S07. Есть окно и API прогресса. Проверь git status и решения В1/В2 до правок.

- Исходные места — `gui/window.py`, [`sync.py:190–221`](../src/opencode_provider_sync/sync.py#L190), [`api.py:674–722`](../src/opencode_provider_sync/api.py#L674), [`errors.py`](../src/opencode_provider_sync/errors.py).
- Создай `gui/jobs.py`, `tests/gui/test_gui_jobs.py`, `tests/test_cancel.py`. Меняй только `gui/window.py`, [`sync.py`](../src/opencode_provider_sync/sync.py), [`api.py`](../src/opencode_provider_sync/api.py), `services.py` и общие документы по §9.
- Подключить start_job и Event по §6, ожидание retry с отменой и ограниченную очередь futures. Добавить проверки в подготовке и непосредственно до commit.
- Соблюдай контракт «Сигналы на GUI-потоке, один terminal result, поколение запроса, отмена только до фиксации». Не вызывать terminate или sleep в UI, не расширять max_concurrency.
- Проверь сценарии — QTimer при задержке, cancel до/во время fetch и backoff, закрытие, поздний сигнал, исключение, commit без отмены. Основной риск — уничтожение активного QThread.
- Выполни K + G и `python -m pytest -q tests/test_cancel.py tests/gui/test_gui_jobs.py`. Приёмка — нет зависшего потока и записи отменённой работы.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s13"></a>
## S13 · Обзор и обнаружение цели

Выполни только S13 в opencode-provider-sync. Прочти [AGENTS](../AGENTS.md), [GUI_SPEC §3.1, 6](GUI_SPEC.md), [карточку S13](GUI_IMPLEMENTATION_PLAN.md#s13), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S12, S05. Scheduler.status подменён в тестах. Проверь git status и решения В1/В2 до правок.

- Исходные места — [`discovery.py`](../src/opencode_provider_sync/discovery.py), [`paths.py`](../src/opencode_provider_sync/paths.py), `services.py`, `gui/window.py`, [`tests/test_discovery.py`](../tests/test_discovery.py).
- Создай `gui/overview.py`, `tests/gui/test_gui_overview.py`. Меняй только `gui/window.py`, `gui/app.py` и общие документы по §9.
- Реализовать первую строку §6, явный выбор TOML и цели, проверку, cache.stats, состояние и расписание, предупреждения. Позднее подключить историю S22.
- Соблюдай контракт «Явный путь GUI передавать как cli_config с корректной подписью источника, при неоднозначности всегда запросить выбор». Не запускать update и не создавать журналы, prefs и кеш. Не выбирать system как доступную цель.
- Проверь сценарии — нет конфигов, несколько с saved, ручной ввод, каталог вместо файла, недоступная цель, system/inline, сломанный TOML. Основной риск — рабочий каталог ярлыка не равен проекту.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_overview.py tests/test_discovery.py tests/test_services.py`. Приёмка — первый запуск и отмена не меняют файлов.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s14"></a>
## S14 · Черновик и сохраняющий формат TOML

Выполни только S14 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §4, 4.1](GUI_SPEC.md), [карточку S14](GUI_IMPLEMENTATION_PLAN.md#s14), [контракт §5](GUI_IMPLEMENTATION_PLAN.md#toml), [В1](GUI_IMPLEMENTATION_PLAN.md#v1), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S11, S06. Согласовано В1. Проверь решения В1/В2 до правок.

- Исходные места — [`settings.py`](../src/opencode_provider_sync/settings.py), [`examples/config.toml`](../examples/config.toml), [`tests/test_settings.py`](../tests/test_settings.py), [`tests/test_overrides.py`](../tests/test_overrides.py).
- Создай `gui/draft.py`, `tests/gui/test_draft.py`. Меняй только [`settings.py`](../src/opencode_provider_sync/settings.py), `gui/window.py` и общие документы по §9.
- Реализовать open_draft, edit_text, edit_value и validate_draft по §§5.1–5.2. Передавать из _check_unknown точные сегменты пути и код ошибки, сохранить прежние сообщения CLI.
- Соблюдай контракт «Один буфер с revision и dirty, None при редактировании означает удалить локальный ключ». Не писать диск. Не создавать второй валидатор и не фильтровать неизвестные поля перед проверкой.
- Проверь сценарии — T1–T2 §8.1, BOM/CRLF, inline и dotted, alias с точкой, массивы с комментариями, неизвестные поля корня и override, сломанный текст. Основной риск — потеря trivia или точности числа.
- Выполни K + G и `python -m pytest -q tests/gui/test_draft.py tests/test_cli_contracts.py tests/test_settings.py tests/test_overrides.py`. Приёмка — No-op тождественен, патч не меняет соседние данные.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s15"></a>
## S15 · Защищённое сохранение TOML

Выполни только S15 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §4, 5, 9](GUI_SPEC.md), [карточку S15](GUI_IMPLEMENTATION_PLAN.md#s15), [контракт §5](GUI_IMPLEMENTATION_PLAN.md#toml), [В1](GUI_IMPLEMENTATION_PLAN.md#v1), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S14, S02. Работает черновик. Проверь решения В1/В2 до правок.

- Исходные места — `gui/draft.py`, [`transaction.py`](../src/opencode_provider_sync/transaction.py), [`state.py`](../src/opencode_provider_sync/state.py), [`paths.py`](../src/opencode_provider_sync/paths.py), `tests/test_write_races.py`.
- Создай `tests/gui/test_draft_save.py`. Меняй только `gui/draft.py`, `gui/window.py` и общие документы по §9.
- Реализовать save_draft, проверку путей, snapshot и повторную валидацию байтов, разрешение конфликтов и save_working_copy по §5.2. Не разрешать запись ошибочного документа в активный путь.
- Соблюдай контракт «Проверка exists+sha, возврат нового снимка только после проверки, invalidation plan». Не менять OpenCode, его state, scheduler и cache. Не затирать чужое при повторе.
- Проверь сценарии — T3 и проверки сохранения из T4 §8.1, гонка двух окон, внешняя правка/удаление/создание, нет прав, ENOSPC, новый файл и смена base_dir, неизвестные значения. Основной риск — подмена отсутствующего файла между просмотром и записью.
- Выполни K + G и `python -m pytest -q tests/gui/test_draft_save.py tests/gui/test_draft.py tests/test_write_races.py`. Приёмка — после ошибки буфер остаётся, внешнее изменение не потеряно.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s16"></a>
## S16 · Визуальная форма и наследование

Выполни только S16 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.2, 4](GUI_SPEC.md), [карточку S16](GUI_IMPLEMENTATION_PLAN.md#s16), [контракт §5](GUI_IMPLEMENTATION_PLAN.md#toml), [В1](GUI_IMPLEMENTATION_PLAN.md#v1), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S13, S15. Готовы валидация и запись. Проверь решения В1/В2 до правок.

- Исходные места — `gui/draft.py`, [`settings.py`](../src/opencode_provider_sync/settings.py), [`examples/config.toml`](../examples/config.toml), `gui/window.py`.
- Создай `gui/controls.py`, `gui/settings_page.py`, `tests/gui/test_gui_settings.py`. Меняй только `gui/window.py`, `gui/overview.py` и общие документы по §9.
- Привязать все строки §5 к global/model. Общие списки и подформы, скрываемые расширенные поля, конфликт override, сброс, диалоги сохранения, выбор пути. При ошибке В1 вывести путь и причину, защитить рабочую копию от формы. Исправление в текстовом режиме относится к S17. Для schedule.time на этом этапе оставить одиночное время. Список добавляется в S24 по §6.1. Добавить две процентные настройки §2.4 с локальным вводом, наследованием и проверкой суммы ядром.
- Соблюдай контракт «Форма создаёт точечный patch с tuple пути. Значения по умолчанию не материализуются при открытии». Не вводить новый TOML-путь. Дублировать бизнес-валидацию запрещено.
- Проверь сценарии — T2 §8.1, параметризация каждой строки, 0/false/[], наследование и возврат, bounds, alias, дублирующий include, смена цели. Основной риск — циклы сигналов и потеря explicit false. Проверить K05 из §8.3 в части этапа.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_settings.py tests/gui/test_draft_save.py tests/test_settings.py`. Приёмка — каждый поддержанный параметр меняется без текстового режима и читается ядром.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s17"></a>
## S17 · Минимальный текстовый режим

Выполни только S17 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §4.1, 9](GUI_SPEC.md), [карточку S17](GUI_IMPLEMENTATION_PLAN.md#s17), [контракт §5](GUI_IMPLEMENTATION_PLAN.md#toml), [В1](GUI_IMPLEMENTATION_PLAN.md#v1), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S16. Есть общая форма. Проверь решения В1/В2 до правок.

- Исходные места — `gui/settings_page.py`, `gui/draft.py`, [`settings.py:946–972`](../src/opencode_provider_sync/settings.py#L946).
- Создай `gui/editor.py`, `tests/gui/test_gui_editor.py`. Меняй только `gui/settings_page.py`, `gui/window.py` и общие документы по §9.
- Сделать editor §5.1, нумерацию, подсветку со state, стандартные действия, переходы, внешний редактор, диалоги dirty и ошибок. Обеспечить явное исправление и удаление неизвестного ключа в QPlainTextEdit по §5.2 без универсального редактора.
- Соблюдай контракт «Текст и форма разделяют revision. Невалидный текст нельзя перезаписать переключением». Без отдельного синтаксического анализатора, поиска, подсказок и IDE. Внешний запуск в тестах подменять.
- Проверь сценарии — T2 и T4 §8.1, многострочные строки обоих видов, # и escape, undo/redo, текст→форма→текст, invalid, discard, конфликт после внешней правки. Основной риск — сброс undo при программном обновлении.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_editor.py tests/gui/test_gui_settings.py tests/gui/test_draft.py`. Приёмка — переходы не теряют буфер, ошибки видимы, Save валидирует.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль C · Проверить В1, сохранение неизвестных полей, комментариев, границы ручного редактора, dirty, внешнюю запись и отмену worker.

<a id="s18"></a>
## S18 · Настроенные модели и каталог

Выполни только S18 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.2, 5](GUI_SPEC.md), [карточку S18](GUI_IMPLEMENTATION_PLAN.md#s18), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S17, S05. Контроль C. Проверь решения В1/В2 до правок.

- Исходные места — [`config.py:255–315,533–550`](../src/opencode_provider_sync/config.py#L255), [`sync.py:224–301`](../src/opencode_provider_sync/sync.py#L224), `gui/controls.py`, `services.py`.
- Создай `gui/tables.py`, `gui/models.py`, `tests/gui/test_gui_models.py`. Меняй только `gui/window.py`, `gui/settings_page.py` и общие документы по §9.
- Реализовать модели §6, поиск, free, scope, исключения, add_missing и overrides. Выбор новой модели создаёт запрос на preview без записи. Сохранять глобальный список отдельно.
- Соблюдай контракт «ModelRef.key и api_id не взаимозаменяемы, изменения после mapToSource». Не выбирать весь каталог при пустом списке вручную. Не восстанавливать удалённые модели из state.
- Проверь сценарии — сортировка и выделение, alias, legacy, reference, неизвестная цена, offline miss, add и отмена, отсутствующая модель. Основной риск — потеря области при переходе из «все».
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_models.py tests/test_services.py tests/test_sync.py`. Приёмка — действия адресуют нужную модель, изменения только в черновике/запросе.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s19"></a>
## S19 · Таблица endpoint и расчёт вариантов

Выполни только S19 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.3–3.5](GUI_SPEC.md), [карточку S19](GUI_IMPLEMENTATION_PLAN.md#s19), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S18, S09, S10. Есть ModelRef и общие контролы. Проверь решения В1/В2 до правок.

- Исходные места — [`selection.py`](../src/opencode_provider_sync/selection.py), [`providers.py`](../src/opencode_provider_sync/providers.py), [`variants.py`](../src/opencode_provider_sync/variants.py), `gui/tables.py`, `gui/models.py`, [`tests/test_reasoning.py`](../tests/test_reasoning.py).
- Создай `tests/gui/test_gui_providers.py`. Меняй только `gui/tables.py`, `gui/models.py`, `gui/controls.py`, [`providers.py`](../src/opencode_provider_sync/providers.py), [`selection.py`](../src/opencode_provider_sync/selection.py) и общие документы по §9.
- Добавить правую часть §6, все колонки, точные списки, причины, лимиты, избранное, калькулятор, поддержку effort и Auto. Дать менять настройки через общие контролы. Показать раздельные источник, время, возраст и свежесть цен каталога и endpoint по §2.3, пересчитывать выбор после ответа. Показать цены чтения и записи, часовую ставку, сортировки и оценку по §2.4. Изменение долей пересчитывает таблицу на текущих данных.
- Соблюдай контракт «Показывать все diagnostics, выбранные, specs и после S20 accepted. Расчёт только через ядро». Локальный sort не меняет порядок sync. Не угадывать статус, цену и возможности.
- Проверь сценарии — Decimal order, приоритет, Q2/Q4/8, unknown last, дубли имён, missing tag, matrix/truncation, conflict и discount+request. Основной риск — перепутанные selected и реально записанные варианты. Дополнительно выполнить P05 из §8.2 в части этапа. Проверить K08 из §8.3 в части этапа.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_providers.py tests/test_limits.py tests/test_endpoint_tags.py tests/test_reasoning.py`. Приёмка — результат соответствует SelectionPlan, все исключения объяснимы. Смена TTL видна без сетевого запроса.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s20"></a>
## S20 · Экран безопасной синхронизации

Выполни только S20 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.2, 5, 6, 9](GUI_SPEC.md), [карточку S20](GUI_IMPLEMENTATION_PLAN.md#s20), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [В2](GUI_IMPLEMENTATION_PLAN.md#v2), [В1](GUI_IMPLEMENTATION_PLAN.md#v1), [сценарии §8.1](GUI_IMPLEMENTATION_PLAN.md#decision-tests), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S19, S07. Проверены stale и отмена. Проверь решения В1/В2 до правок.

- Исходные места — [`sync.py`](../src/opencode_provider_sync/sync.py), `gui/window.py`, `gui/jobs.py`, `gui/models.py`, `tests/test_update_commit.py`.
- Создай `gui/sync_page.py`, `tests/gui/test_gui_sync.py`. Меняй только `gui/window.py`, `gui/models.py`, `gui/overview.py` и общие документы по §9.
- Соединить три независимых действия, область и режимы источников, refresh, сводку и redacted diff, явную фиксацию, invalidation и повторное чтение. Отобразить реальные accepted и причины удаления, сохранения и пропуска из VariantDecision. При ошибке TOML заблокировать preview и apply, сбросить подтверждение. Подключить принудительное обновление по §2.3 с защитой В2 и сбросом preview.
- Соблюдай контракт «Один активный PreparedUpdate в закрытом поле, кнопка только при can_apply и совпадении поколения». Не парсить stdout и не повторять run_update для GUI. Не запускать update при сохранении.
- Проверь сценарии — T5 и E8 §8.1, паритет CLI, смена настроек/цели/метаданных, stale, offline, refresh, частичный успех, отмена и повторная синхронизация. Основной риск — устаревший сигнал активирует кнопку повторно. Дополнительно выполнить P05 из §8.2 в части этапа.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_sync.py tests/test_update_plan.py tests/test_update_commit.py tests/test_safe_output.py`. Приёмка — записано только подтверждённое, повтор без изменений. После ошибки видно время прежних цен.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s21"></a>
## S21 · Экран резервных копий

Выполни только S21 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §5, 6](GUI_SPEC.md), [карточку S21](GUI_IMPLEMENTATION_PLAN.md#s21), [контракт §3](GUI_IMPLEMENTATION_PLAN.md#commit), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S20, S08. Есть проверенный recovery. Проверь решения В1/В2 до правок.

- Исходные места — `recovery.py`, [`backup.py`](../src/opencode_provider_sync/backup.py), `gui/sync_page.py`, `tests/test_recovery.py`.
- Создай `gui/backups.py`, `tests/gui/test_gui_backups.py`. Меняй только `gui/window.py`, `gui/overview.py` и общие документы по §9.
- Подключить список, проверку, ручную копию, restore preview, подтверждение и режим восстановления после прерывания §3.3. Перечитать состояние после записи.
- Соблюдай контракт «Проверка по имени и версии, полная замена файла явно названа». Не показывать сырые данные. Не удалять backup вручную из GUI.
- Проверь сценарии — пусто, corrupt, чужая цель, повтор, сломанная цель, состояние отсутствует, смена копии после preview, аварийная пара. Основной риск — перепутанные цели и версии.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_backups.py tests/test_recovery.py tests/test_cli.py`. Приёмка — выбор не применяется автоматически, отмена сохраняет байты.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s22"></a>
## S22 · Журнал и последний успех

Выполни только S22 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.1, 5, 6](GUI_SPEC.md), [карточку S22](GUI_IMPLEMENTATION_PLAN.md#s22), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S20, S04. Есть CommitResult. Проверь решения В1/В2 до правок.

- Исходные места — [`logging_utils.py`](../src/opencode_provider_sync/logging_utils.py), [`cli.py:780–931`](../src/opencode_provider_sync/cli.py#L780), `gui/overview.py`, [`tests/test_scheduled_log.py`](../tests/test_scheduled_log.py).
- Создай `gui/journal.py`, `tests/gui/test_gui_journal.py`, `tests/test_log_concurrency.py`. Меняй только [`logging_utils.py`](../src/opencode_provider_sync/logging_utils.py), `gui/sync_page.py`, `gui/window.py`, `gui/overview.py`, [`cli.py`](../src/opencode_provider_sync/cli.py) и общие документы по §9.
- Переиспользовать запись start/result, добавить защищённое чтение и межпроцессную ротацию §6, локальные события GUI, привязку успеха к цели.
- Соблюдай контракт «Последний подтверждённый результат либо неизвестно. Ошибка журнала не меняет exit». Без двойной записи, stderr при windowed и показа произвольных строк логов.
- Проверь сценарии — две цели и два процесса, rollover, обрыв, подставные данные, no_changes, отсутствие доступа, отказ логирования. Основной риск — неполный блок после ротации.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_journal.py tests/test_log_concurrency.py tests/test_scheduled_log.py tests/test_safe_output.py`. Приёмка — записи читаемы, не приписаны чужой цели, dry-run без журнала.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s23"></a>
## S23 · Идентичность задач и команда запуска

Выполни только S23 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §2, 6, 7](GUI_SPEC.md), [карточку S23](GUI_IMPLEMENTATION_PLAN.md#s23), [контракт §7](GUI_IMPLEMENTATION_PLAN.md#build), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S05, S11. Подготовлены фейки трёх платформ. Проверь решения В1/В2 до правок.

- Исходные места — [`scheduler.py`](../src/opencode_provider_sync/scheduler.py), [`cli.py:1241–1289`](../src/opencode_provider_sync/cli.py#L1241), [`scripts/install.ps1`](../scripts/install.ps1), [`tests/test_scheduler.py`](../tests/test_scheduler.py).
- Создай `tests/test_schedule_identity.py`. Меняй только [`scheduler.py`](../src/opencode_provider_sync/scheduler.py), [`cli.py`](../src/opencode_provider_sync/cli.py), [`tests/test_scheduler.py`](../tests/test_scheduler.py), `settings.py`, `examples/config.toml` и общие документы по §9.
- Ввести проверку принадлежности перед изменениями, безопасные имя и пути, timeout с повторным status. Выделить выбор существующего Python CLI и соседнего frozen EXE. Сохранить настройки Windows и декодирование. Реализовать §6.1 и §2.3 для расписания. Поддержать строку и массив schedule.time, повторяемый --time, update --yes --quiet --refresh и миграцию трёх платформ по подтверждению.
- Соблюдай контракт «build_scheduled_command с прежними kwargs и необязательным явным launcher, argv по §7. ScheduleResult.installed допускает None». Только run_fn/mock. Никаких реальных команд даже для status. Не выбирать PATH вместо frozen CLI.
- Проверь сценарии — неоднозначная/чужая задача, повтор, переименование, AccessDenied, CP866, cron collision, launchd label, pythonw, frozen с пробелами. Основной риск — отличия прежнего .cmd и EXE, старое имя. Дополнительно выполнить P06–P08 из §8.2 в части этапа.
- Выполни K + G и `python -m pytest -q tests/test_schedule_identity.py tests/test_scheduler.py tests/test_cli.py`. Приёмка — нет записи при сомнении, команда не запускает GUI. Два запуска внутри TTL получают новые данные, старые команды работают.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s24"></a>
## S24 · Диалог расписания

Выполни только S24 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3.1, 6, 7](GUI_SPEC.md), [карточку S24](GUI_IMPLEMENTATION_PLAN.md#s24), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S22, S23. Контракт проверки принадлежности готов. Проверь решения В1/В2 до правок.

- Исходные места — [`scheduler.py`](../src/opencode_provider_sync/scheduler.py), `gui/overview.py`, `gui/settings_page.py`, `tests/test_schedule_identity.py`.
- Создай `gui/schedule.py`, `tests/gui/test_gui_schedule.py`. Меняй только `gui/overview.py`, `gui/window.py`, `gui/settings_page.py`, `gui/controls.py` и общие документы по §9.
- Подключить статус и отдельные явные действия установки/снятия, показать местное время, цель и команду. Проверить dirty и влияние переноса EXE, смены имени и профиля. По §6.1 добавить общий список времени в форму и диалог, показать все запуски и необходимость переустановки старой задачи для --refresh.
- Соблюдай контракт «Статус снова читать после действия, различать unknown и отсутствует». Не вызывать CLI, не менять задачу при save/close. Никогда не запрашивать повышение прав.
- Проверь сценарии — FakeScheduler, отказ, отмена, ошибка доступа, изменённый путь, смена имени, повтор, отсутствие EXE, закрытие. Основной риск — ошибочное отображение желаемого времени как фактического. Дополнительно выполнить P07 из §8.2 в части этапа.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_schedule.py tests/test_schedule_identity.py tests/test_scheduler.py`. Приёмка — только явное подтверждение вызывает изменение в fake. Доступны добавление и удаление времени, сохранение TOML не меняет задачу ОС.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль D · Проследить от GUI до записи и восстановления, проверить секреты, конкуренцию, идентичность задач и отсутствие побочных эффектов.

<a id="s25"></a>
## S25 · Локализация, темы и доступность

Выполни только S25 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §3, 4.1, 9](GUI_SPEC.md), [карточку S25](GUI_IMPLEMENTATION_PLAN.md#s25), [контракт §6](GUI_IMPLEMENTATION_PLAN.md#ui), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S24, S21. Контроль D. Проверь решения В1/В2 до правок.

- Исходные места — `gui/i18n.py`, `gui/window.py`, `все страницы gui/`, [`pyproject.toml`](../pyproject.toml), [`MANIFEST.in`](../MANIFEST.in).
- Создай `gui/resources/ru.json`, `gui/resources/en.json`, `gui/resources/app.ico`, `tests/gui/test_gui_i18n.py`. Меняй только `gui/i18n.py`, `gui/app.py`, `gui/window.py`, `gui/*.py` с надписями, [`pyproject.toml`](../pyproject.toml), [`MANIFEST.in`](../MANIFEST.in) и общие документы по §9.
- Завершить tr и параметры, добавить ресурс с проверенными правами, QPalette, клавиатуру, настройки ui.json, восстановление положения и DPI по §6.
- Соблюдай контракт «Покрыть в том числе ошибки и состояния пустых таблиц, английские идентификаторы неизменны». Не сохранять секреты, не переводить контракт CLI, не трогать TOML.
- Проверь сценарии — паритет ключей и параметров, смена языка при dirty, обе темы, повреждённый ui.json, Tab, ручное DPI. Основной риск — отсутствующие ресурсы и обрезанные подписи.
- Выполни K + G и `python -m pytest -q tests/gui/test_gui_i18n.py tests/gui/test_gui_shell.py tests/gui/test_gui_editor.py`. Приёмка — нет недоступных действий и сброшенного черновика, ресурсы в пакете.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s26"></a>
## S26 · Сборка Windows и проверка состава

Выполни только S26 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §7, 9](GUI_SPEC.md), [карточку S26](GUI_IMPLEMENTATION_PLAN.md#s26), [контракт §7](GUI_IMPLEMENTATION_PLAN.md#build), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S25, S23. Есть отдельная Windows x64 среда сборки. Проверь решения В1/В2 до правок.

- Исходные места — [`pyproject.toml`](../pyproject.toml), [`MANIFEST.in`](../MANIFEST.in), [`LICENSE`](../LICENSE), `gui_entry.py`, [`scheduler.py`](../src/opencode_provider_sync/scheduler.py), [`tests/test_examples.py`](../tests/test_examples.py).
- Создай `packaging/windows/gui_main.py`, `packaging/windows/cli_main.py`, `packaging/windows/provider_sync.spec`, `packaging/windows/NOTICES.md`, `packaging/windows/constraints.txt`, `tests/test_frozen.py`. Меняй только [`pyproject.toml`](../pyproject.toml), [`MANIFEST.in`](../MANIFEST.in) и общие документы по §9.
- Определить freeze extra, выбрать проверенные версии, создать spec и два входа §7. Собрать чистую папку, проверить комплект и лицензии. Указать в README предварительный локальный запуск.
- Соблюдай контракт «Оба EXE рядом, GUI windowed и CLI console, стабильные абсолютные пути». Не использовать one-file, не менять CLI wrapper, не встраивать данные рабочего профиля.
- Проверь сценарии — независимость cwd, наличие платформенного плагина, иконки и переводов, --version, --help, отсутствие коллизий DLL. Основной риск — скрытая зависимость от Python и Qt разработчика.
- Выполни K + G + B и `python -m pytest -q tests/test_frozen.py tests/test_gui_entry.py tests/test_examples.py`. Приёмка — локальный B зелёный, есть инвентаризация зависимостей.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись.

<a id="s27"></a>
## S27 · CI и проверка на чистых системах

Выполни только S27 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §7, 9](GUI_SPEC.md), [карточку S27](GUI_IMPLEMENTATION_PLAN.md#s27), [контракт §8](GUI_IMPLEMENTATION_PLAN.md#test), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S26. Есть Windows VM без Python и доступные тестовые ОС либо критерий остаётся открытым. Проверь решения В1/В2 до правок.

- Исходные места — [`.github/workflows/ci.yml`](../.github/workflows/ci.yml), [`requirements-audit.txt`](../requirements-audit.txt), `packaging/windows/`, `tests/gui/`.
- Создай `docs/tests/GUI_030_SMOKE.md`. Меняй только [`.github/workflows/ci.yml`](../.github/workflows/ci.yml), `packaging/windows/constraints.txt` при уточнении версий и общие документы по §9.
- Добавить jobs §7 и протокол §8 с чистой VM, wheel вне checkout на трёх ОС, smoke ZIP и аудит зависимостей. Проверить артефакты на лишние пути.
- Соблюдай контракт «CI только собирает и проверяет, без публикации. Реальный удалённый запуск отдельно по разрешению». Не имитировать успешную проверку VM локальным runner. Сеть и scheduler в smoke подменены.
- Проверь сценарии — K/G по матрице, B, ручной сценарий Windows §8, Linux/macOS, архив с лицензиями. Основной риск — Qt offscreen не покрывает desktop.
- Выполни K + G + B и `python -m pytest -q tests/test_frozen.py tests/gui/test_gui_shell.py tests/gui/test_gui_schedule.py`. Приёмка — есть протокол с доказательствами, отсутствующие среды явно блокируют соответствующий PASS.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль E · Независимо проверить комплект, лицензии, VM без Python, матрицу CI и доказательства §9 GUI_SPEC.

<a id="s28"></a>
## S28 · Приёмка версии и документация

Выполни только S28 в opencode-provider-sync. Прочти [правила исполнителя](#правила-исполнителя), [GUI_SPEC §1–10](GUI_SPEC.md), [карточку S28](GUI_IMPLEMENTATION_PLAN.md#s28), [контракт §8](GUI_IMPLEMENTATION_PLAN.md#test), [проверки §8–9](GUI_IMPLEMENTATION_PLAN.md#test) и [журнал](GUI_PROGRESS.md). Зависимости — S27. Пройден контроль E, закрыты обязательные проверки. Проверь решения В1/В2 до правок.

- Исходные места — `GUI_SPEC.md`, `GUI_ARCHITECTURE_AUDIT.md`, `GUI_PROGRESS.md`, [`README.md`](../README.md), [`README.ru.md`](../README.ru.md), [`SECURITY.md`](../SECURITY.md), `examples/`, [`tests/test_examples.py`](../tests/test_examples.py).
- Создай `docs/GUI_ACCEPTANCE.md`. Меняй только [`pyproject.toml`](../pyproject.toml), [`__init__.py`](../src/opencode_provider_sync/__init__.py), [`README.md`](../README.md), [`README.ru.md`](../README.ru.md), [`SECURITY.md`](../SECURITY.md), [`CHANGELOG.md`](../CHANGELOG.md), [`PROGRESS.md`](../PROGRESS.md), [`examples/config.toml`](../examples/config.toml) и общие документы по §9.
- Сверить каждый критерий §9 с протоколами, обновить инструкции GUI/CLI, миграцию и расписание, версии 0.3.0 в двух местах, повторить сборку и smoke финальных байтов.
- Соблюдай контракт «Результат только кандидат. При пробеле вернуть соответствующий этап на проверку». Без публикации, тегов, установки задач или самостоятельного исправления спорного требования.
- Проверь сценарии — проверка версии и примеров, старого пакета без extra, нового wheel и ZIP, вся приёмка §8. Основной риск — разъезд документации, версии и проверенного архива.
- Выполни K + G + B и `python -m pytest -q tests/test_examples.py tests/test_cli_contracts.py tests/test_frozen.py`. Приёмка — владелец получает таблицу PASS/FAIL с доказательствами, нет открытых P0/P1 для готового кандидата.

Работай только с временным профилем, mock API и Scheduler. Не меняй реальные конфиги, задачи, GUI_SPEC и чужие файлы. Без коммитов и публикации. Запиши команды, результаты и нерешённые риски в GUI_PROGRESS.md, отчитайся о diff и остановись. Перед продолжением рекомендован контроль F · Финальный аудит версии, документации и неизменности проверенных артефактов. Передать владельцу без публикации.
