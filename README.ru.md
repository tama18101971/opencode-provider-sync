# opencode-provider-sync

Безопасный менеджер **вариантов выбора провайдера OpenRouter** для **OpenCode 2.2.6+**.

Инструмент определяет, какие upstream-провайдеры (endpoint'ы) обслуживают настроенные вами
модели OpenRouter, и поддерживает в конфигурации OpenCode варианты выбора провайдера. Начиная с
0.2.0 он также умеет объединять выбор провайдера и уровень reasoning effort OpenRouter в одном
варианте (например, `Provider: Fireworks Spot | High`) и ограничивать количество генерируемых
вариантов, чтобы длинный список корректно отображался в OpenCode Desktop.

Это улучшенный самостоятельный форк проекта
[Arnaud-Mat/opencode-openrouter-providers](https://github.com/Arnaud-Mat/opencode-openrouter-providers)
(MIT). Форк ориентирован на актуальный формат конфигурации OpenCode v2, безопасность
конфигурации, защиту от сетевых сбоев и предсказуемую работу в Windows 11 (также поддерживаются
Linux и macOS).

> English version: [README.md](README.md)

## Как это выглядит

![Выбор провайдера OpenRouter и reasoning effort в OpenCode](docs/screen0.jpg)

Программа позволяет выбирать провайдера OpenRouter и уровень reasoning effort непосредственно в
интерфейсе OpenCode, без ручного редактирования JSON-конфигурации. На скриншоте показан режим
reasoning matrix с выбранным вариантом провайдера и уровня reasoning effort.

## Чем отличается от оригинала

| Область | Оригинальный проект | Этот форк |
| --- | --- | --- |
| Формат конфигурации | Устаревший объект `provider.openrouter.models...variants` | Актуальный массив `providers.openrouter.models.<model>.variants` с `body.provider` |
| OpenCode 2.2.6 | Игнорируется, если уже есть `providers.openrouter.models` | Проверено на OpenCode 2.2.6 (см. `docs/UPSTREAM_AUDIT.md`) |
| Пользовательские variants | Перезаписываются для всех сгенерированных моделей | Не перезаписываются; владение хранится отдельно; конфликты имён пропускаются с предупреждением |
| Reasoning-варианты | Могли быть потеряны | Сохраняются; id управляемых вариантов начинаются с `Provider: ` и не пересекаются со встроенными `low`/`high`/`max` |
| JSONC | Регулярное выражение для trailing comma могло портить строки; файл переписывался целиком | Посимвольный JSONC-парсер с позициями; правится только нужный массив `variants`; сохраняются комментарии, форматирование, BOM, CRLF/LF, отступы и неизвестные поля |
| Охват моделей | Скачивает и добавляет весь каталог | По умолчанию только уже настроенные в OpenCode модели OpenRouter |
| Ошибки API | Возвращаются как пустой результат; нет повторов/backoff/валидации | Строгая валидация; пустой/битый/частичный ответ никогда не удаляет варианты; повторы с exponential backoff для 429/5xx/таймаутов |
| Кеш и offline | Нет | Локальный кеш (по умолчанию 6 ч), TTL, offline-режим, защита от удаления по устаревшему кешу |
| Запись | Прямая перезапись, один `.bak` | Блокировка, проверка изменений, резервные копии с датой и SHA-256 (хранятся 10), временный файл + fsync + атомарная замена с повторами для Windows, откат при сбое |
| Установка | cron/launchd и обновление запускаются без согласия | Расписание только по явному согласию; Windows Task Scheduler + cron + launchd; без прав администратора |
| Секреты | Могли попасть в вывод | Редактируются в логах и diff; API-ключи не читаются и не передаются |

Подробный аудит: [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).

## Системные требования

- **OpenCode Desktop или CLI 2.2.6 или новее** (конфигурация v2 с `providers.*`).
- **Python 3.10+** (локально проверено на 3.12; CI проверяет 3.10–3.13).
- Доступ к публичному **OpenRouter API** по HTTPS. API-ключ OpenRouter **не требуется** и не
  используется для получения публичных метаданных моделей и провайдеров. Авторизация запросов
  к моделям остаётся ответственностью OpenCode и настраивается там.
- Основная целевая платформа — **Windows 11 x64**; Linux и macOS поддерживаются.
- Права администратора/root не требуются.

Зависимости: на Python 3.11+ **нет внешних зависимостей**; на Python 3.10 устанавливается
backport `tomli`, так как в стандартной библиотеке `tomllib` появился только в 3.11.

## Установка

### Windows 11 (PowerShell, без администратора)

Из корня репозитория:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\install.ps1
```

Параметр `-ExecutionPolicy Bypass` действует только на этот процесс; скрипт **не изменяет**
системную политику выполнения PowerShell. Если локальные скрипты уже разрешены, можно запустить
`.\scripts\install.ps1`.

Установщик:

1. Находит Python 3.10+ (`py -3`, `python`, `python3` или `-PythonPath <путь>`).
2. Создаёт отдельное виртуальное окружение в `%LOCALAPPDATA%\opencode-provider-sync\venv`.
3. Устанавливает пакет и создаёт обёртку
   `%LOCALAPPDATA%\opencode-provider-sync\bin\opencode-provider-sync.cmd`.
4. Добавляет этот `bin` в **пользовательский** `PATH` (без прав администратора).
5. Опционально спрашивает, установить ли ежедневное расписание (по умолчанию **Нет**).
   `-WithSchedule` — установить без вопроса, `-NoSchedule` — не спрашивать,
   `-ScheduleTime HH:MM` — время по локальным часам (по умолчанию `08:00`).

Установщик **не изменяет** конфигурацию OpenCode, **не запускает** обновление и **не меняет**
политику выполнения. После установки откройте новый терминал и перейдите к разделу
[Быстрый старт](#быстрый-старт).

Удаление:

```powershell
.\scripts\uninstall.ps1
# данные инструмента и резервные копии сохраняются; удаление данных — только после отдельного подтверждения
.\scripts\uninstall.ps1 -RemoveData
```

### Linux / macOS

```bash
./scripts/install.sh
# опциональное явное согласие на ежедневное расписание:
./scripts/install.sh --with-schedule --schedule-time 08:00
```

Скрипт создаёт venv в `${XDG_DATA_HOME:-~/.local/share}/opencode-provider-sync`, обёртку в
`~/.local/bin/opencode-provider-sync` (переопределяется `OPENCODE_PROVIDER_SYNC_BIN_DIR`), не
трогает конфигурацию OpenCode и не запускает обновление.

Удаление: `./scripts/uninstall.sh` (данные и резервные копии сохраняются) или
`./scripts/uninstall.sh --purge-data` (явное удаление данных инструмента).

### Ручная установка / pip (любая ОС)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    POSIX: source .venv/bin/activate
python -m pip install .
opencode-provider-sync --version
```

Установка скачанного релизного артефакта вместо клона репозитория (пакет не опубликован на
PyPI):

```bash
python -m pip install opencode_provider_sync-0.2.0-py3-none-any.whl
opencode-provider-sync --version
```

### Настольный GUI (опционально)

Настольный GUI — опциональный extra для ветки разработки 0.3.0; CLI не зависит от Qt и TOMLKit.
Установка из клона репозитория:

```bash
python -m pip install ".[gui]"
# или из установленного пакета: pip install "opencode-provider-sync[gui]"
opencode-provider-sync-gui
```

Отдельная точка входа `opencode-provider-sync-gui` устанавливается и без extra. Если PySide6 или
TOMLKit отсутствует, она выводит инструкцию по установке (или показывает штатное диалоговое
сообщение Windows, когда stderr недоступен) и завершается с ненулевым кодом. Оболочка содержит
окно с навигацией из шести разделов, общую строку цели/статуса/прогресса/отмены и встроенные
стартовые подписи русского и английского языков. Страница обзора выполняет безопасное
обнаружение и проверку цели только на чтение (глобальная конфигурация, проверка JSONC/TOML,
legacy/v2, владение, кеш и расписание) с обязательным выбором при нескольких целях; остальные
страницы появятся на последующих этапах 0.3.0. Первый запуск и закрытие окна не записывают
конфигурацию, предпочтения, кеш, резервные копии или журналы.

## Быстрый старт

```powershell
# 1. Показать найденные конфигурации OpenCode и выбранный файл
opencode-provider-sync discover

# 2. Предпросмотр плана и diff с редактированием секретов; ничего не записывается
opencode-provider-sync update --dry-run --diff

# 3. Применить (в интерактивном режиме запрашивается подтверждение)
opencode-provider-sync update

# 4. Для автоматических запусков обязателен --yes
opencode-provider-sync update --yes
```

Если найдено несколько файлов конфигурации, инструмент **не выбирает файл молча**. Укажите
`--config "C:\путь\opencode.jsonc"`, выберите вариант интерактивно, задайте `config_path` в
TOML-настройках инструмента или используйте сохранённую цель предыдущего успешного обновления.

### Команды

| Команда | Назначение |
| --- | --- |
| `discover` | Показать найденные конфигурации OpenCode, источники, порядок загрузки и выбор цели |
| `list-models` | Список моделей OpenRouter (API/кеш); поддерживает `--free-only`, `--exclude-model`, `--json` |
| `list-providers --model ID [--explain] [--json] [--cache-prices]` | Провайдеры/endpoint'ы модели: фильтры, выбор после `max_providers`, избранные, поддержка reasoning, тарифы чтения/записи кеша, причины исключения |
| `update [--explain] [--refresh]` | Рассчитать и применить варианты провайдеров/reasoning для выбранных настроенных моделей; `--refresh` обходит свежий кеш |
| `status` | Цель, валидность конфигурации, состояние владения, режим reasoning/лимиты, резервные копии, кеш, расписание |
| `validate` | Проверить конфигурацию OpenCode (JSONC + структурные проверки) |
| `backup [--list]` | Создать резервную копию сейчас (пропускает создание только при совпадении конфигурации и state с последней проверенной копией) или показать список |
| `restore [BACKUP] [--latest] [--list]` | Проверить целостность и восстановить копию (`--dry-run`, `--diff`, `--yes`) |
| `install-schedule` | Установить опциональное ежедневное обновление (подтверждение или `--yes`) |
| `uninstall-schedule` | Удалить запланированное обновление |

Общие параметры: `--config PATH`, `--settings PATH`, `--sort {name,input,output,request_cost,priority,cache_read,cache_write}`,
`--exclude-provider PATTERN` (можно повторять), `--dry-run`, `--diff`, `--offline`, `--no-cache`,
`--allow-stale-cache`, `--verbose`, `--quiet`, `--yes`, `--lock-timeout SECONDS`, `--help`,
`--version`.

Параметры `update`/`list-models`: `--model ID` (можно повторять), `--free-only`,
`--exclude-model PATTERN`; для `update` также `--add-missing` и `--refresh` (игнорировать свежий
кеш и запросить актуальные метаданные OpenRouter; нельзя сочетать с `--offline`); для `update` и
`list-providers` — `--explain` (подробная диагностика без перегрузки обычного вывода).
`list-providers --cache-prices` добавляет тарифы чтения/записи кеша (включая отдельную колонку
часовой записи, если она опубликована) в таблицу и расширенные поля JSON для провайдеров.
`update` и `list-providers` также принимают `--min-quantization-bits N` (0 отключает минимум) и
`--allow-unknown-quantization` / `--no-allow-unknown-quantization`. Явные флаги CLI перекрывают
глобальные настройки TOML и override модели; для остальных команд эти флаги отклоняются.

### Примеры

```powershell
opencode-provider-sync list-models --free-only
opencode-provider-sync list-providers --model "deepseek/deepseek-v4.1-flash-1214"
opencode-provider-sync list-providers --model "deepseek/deepseek-v4.1-flash-1214" --sort output --exclude-provider morph
opencode-provider-sync update --model "deepseek/deepseek-v4.1-flash-1214" --dry-run --diff
opencode-provider-sync update --free-only --yes
opencode-provider-sync backup --config "C:\Users\me\.config\opencode\opencode.jsonc" --list
opencode-provider-sync restore --latest --dry-run --diff
opencode-provider-sync validate
```

Идентификаторы моделей в примерах иллюстративны; актуальные смотрите через `list-models` и
`list-providers`.

## Что записывается в OpenCode

Для каждой выбранной модели OpenRouter инструмент поддерживает записи в **актуальном** формате
OpenCode v2:

```jsonc
"providers": {
  "openrouter": {
    "models": {
      "deepseek/deepseek-v3.2": {
        "variants": [
          // пользовательский вариант — не изменяется
          { "id": "high", "settings": { "reasoningEffort": "high" } },
          // варианты инструмента (учёт владения — в отдельном state-файле):
          {
            "id": "Provider: Venice",
            "body": {
              "provider": { "only": ["venice/fp8"], "allow_fallbacks": false }
            }
          },
          {
            "id": "Provider: Auto (OpenRouter)",
            "body": { "provider": { "sort": "price" } }
          }
        ]
      }
    }
  }
}
```

- Один вариант на endpoint `tag` (а не просто на отображаемое имя провайдера). Если у нескольких
  endpoint'ов одинаковое имя, добавляется тег: `Provider: Fireworks (fireworks/turbo)`.
- Префикс `Provider: ` защищает от конфликтов со встроенными reasoning-вариантами (`low`, `high`,
  `max`, ...) и с пользовательскими вариантами.
- `routing.allow_fallbacks = true` заменяет `allow_fallbacks: false` на мягкую привязку (в
  reasoning-вариантах также добавляется `require_parameters: true`).
- `routing.include_auto_variant = false` убирает `Provider: Auto (OpenRouter)`.
- В режимах reasoning id получает суффикс ` | Effort` (`Provider: Fireworks Spot | High`), а
  вариант содержит `"settings": {"reasoning": {"effort": "high"}}` и pin в `"body.provider"`.
  Auto-вариант с reasoning добавляет `provider.require_parameters = true`.
- Обновляются и удаляются только варианты, принадлежащие инструменту (точный снимок хранится в
  отдельном state-файле). Пользовательские, изменённые или неизвестные варианты считаются
  пользовательскими и не перезаписываются; конфликт имён выводится как предупреждение.
- Сохраняются комментарии, завершающие запятые, форматирование, порядок ключей, BOM/кодировка,
  окончания строк, сторонние провайдеры, MCP-серверы, агенты, плагины, модели, API-ключи,
  `disabled_providers`, `enabled_providers`, настройки интерфейса, reasoning-настройки и
  неизвестные поля.
- Повторный запуск с неизменившимися данными идемпотентен: нет записи конфигурации, нет новой
  резервной копии, нет изменения state.

Пример до и после: [examples/opencode.before.jsonc](examples/opencode.before.jsonc) и
[examples/opencode.after.jsonc](examples/opencode.after.jsonc).

## Выбор моделей

По умолчанию `update` обрабатывает **только уже настроенные в OpenCode модели OpenRouter**:
модели из `providers.openrouter.models`, ссылки в `"model": "openrouter/..."`, ссылки моделей в
агентах/командах, а также ранее управляемые модели из state-файла. Весь каталог OpenRouter
автоматически не добавляется.

- `--model ID` — обновить только указанные модели. Модель должна быть настроена в OpenCode;
  чтобы явно добавить ненастроенную модель, используйте `--add-missing` (или
  `allow_new_models = true` в настройках инструмента).
- `--free-only` — только модели, у которых по данным API `prompt == 0` и `completion == 0`.
  Модели с неизвестной/переменной ценой (`-1`, например `openrouter/auto`) бесплатными **не**
  считаются.
- `--exclude-model PATTERN` / `exclude_models` — исключить точные id или glob-шаблоны.
- `models = [...]` в настройках — собственный список управляемых моделей. Не настроенные в
  OpenCode модели пропускаются с предупреждением, если `allow_new_models = false`.
- `--exclude-provider NAME_OR_TAG` / `exclude_providers` / `filters.include_providers` —
  фильтрация провайдеров по имени, базовому slug (`venice`) или точному тегу (`venice/fp8`).
- `--include-endpoint-tag TAG` / `--exclude-endpoint-tag TAG` / `filters.include_endpoint_tags` /
  `filters.exclude_endpoint_tags` — точные списки полных тегов endpoint'ов с учётом регистра
  (повторяемые CLI-флаги). Они не сопоставляют имя провайдера или базовый slug (`a` не совпадает
  с `a/q`); значения до и после имени команды объединяются в порядке аргументов, переданный
  CLI-список заменяет унаследованный, а явный пустой список в override модели очищает глобальный
  список.

Если у модели стало меньше провайдеров, варианты инструмента для исчезнувших провайдеров
удаляются. Если точный запрошенный endpoint модели вернул HTTP 404 (модель больше не существует),
варианты инструмента для неё удаляются, а пользовательские варианты остаются; 404 от другого или
перенаправленного ресурса считается ошибкой и сохраняет варианты. Пустой, битый, частичный или
неоднозначный ответ (включая дубли ключей JSON, некорректную/противоречивую `Content-Length`,
сомнительные поля кеша или неполные метаданные), таймауты и сетевые ошибки **никогда** не удаляют
и не заменяют варианты: затронутая модель пропускается с сохранением владения, независимые модели
обновляются, а причина выводится в лог.

## Собственная конфигурация инструмента

Настройки инструмента хранятся в отдельном TOML-файле (никогда не внутри конфигурации OpenCode):

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\config.toml`
- Linux/macOS: `$XDG_CONFIG_HOME/opencode-provider-sync/config.toml` (или `~/.config/...`)
- Или укажите `--settings PATH`. Переменная `OPENCODE_PROVIDER_SYNC_HOME` переопределяет весь
  каталог инструмента (удобно для тестов/portable-режима).

**Совместимость:** `filters.include_endpoint_tags` и `filters.exclude_endpoint_tags` — новые
TOML-ключи. Версия 0.2.0 отклоняет их как неизвестные настройки и не сможет загрузить такой файл;
обновите все запуски, включая команду/пакет задачи планировщика, до добавления этих ключей.
Старый TOML без новых ключей продолжает работать без изменений.

Полный пример с комментариями: [examples/config.toml](examples/config.toml). Основные параметры:

```toml
config_path = ""                 # явный путь к конфигурации OpenCode (опционально)
models = []                      # пусто = все настроенные модели OpenRouter
exclude_models = []
exclude_providers = []
preferred_providers = ["venice", "together"]
sort = "request_cost"            # name | input | output | request_cost | priority
allow_new_models = false
min_providers = 2
max_providers = 0                 # 0 = без ограничения; лимит endpoint'ов после сортировки
max_variants = 0                  # 0 = без ограничения; управляемые варианты включая Auto
always_include_providers = []     # избранные endpoint'ы с резервированием места
lock_timeout_seconds = 10.0

[filters]
# min_context = 32000
# max_input_price_per_million = 2.0
# max_output_price_per_million = 10.0
require_tools = false
require_reasoning = false
require_parameters = []
quantizations = []
min_quantization_bits = 0        # 0 = отключено; только точные метки из белого списка
allow_unknown_quantization = false
include_unavailable = false
include_providers = []
include_endpoint_tags = []       # точные полные теги, с учётом регистра; пусто = все
exclude_endpoint_tags = []       # точные полные теги; приоритет над include_endpoint_tags

[cost]
input_tokens = 10000
output_tokens = 2000
# Доля входных токенов, читаемых из / записываемых в стандартный prompt-кеш.
# По умолчанию обе равны 0; сумма не должна превышать 100. Пример: 99.88 / 0.
cache_read_percent = 0
cache_write_percent = 0

[routing]
allow_fallbacks = false
include_auto_variant = true

[reasoning]
mode = "disabled"                 # disabled (поведение v0.1) | fixed | matrix
default_effort = "high"           # none | minimal | low | medium | high | xhigh | max
efforts = ["low", "high", "max"]  # для matrix; дубликаты удаляются
unsupported_policy = "skip"       # skip | include_unknown | error

# [model_overrides."deepseek/deepseek-v4.1-flash-1214"]
# max_providers = 5
# always_include_providers = ["fireworks/spot"]
# [model_overrides."deepseek/deepseek-v4.1-flash-1214".filters]
# min_context = 1000000
# require_reasoning = true
# include_endpoint_tags = ["fireworks/spot"]
# exclude_endpoint_tags = []
# [model_overrides."deepseek/deepseek-v4.1-flash-1214".reasoning]
# mode = "matrix"
# efforts = ["high", "max"]

[cache]
enabled = true
ttl_hours = 6.0
allow_stale_updates = false

[network]
timeout_seconds = 20.0
retries = 3
backoff_base_seconds = 1.0
backoff_max_seconds = 30.0
max_concurrency = 4

[backups]
keep = 10
# dir = ""

[logging]
level = "INFO"
# file = ""
scheduled_max_bytes = 1048576    # ротация scheduled-update.log при 1 MiB
scheduled_backup_count = 3       # хранить 3 архивных файла (.1 ... .3)

[schedule]
time = "08:00"
task_name = "OpenCodeProviderSync"
```

### Фильтрация и сортировка

Фильтры используют только данные публичного API OpenRouter, ничего не выдумывается:

- шаблоны имени провайдера / тега endpoint'а (`include_providers`, `exclude_providers`);
- точные списки тегов endpoint'ов (`filters.include_endpoint_tags`, `filters.exclude_endpoint_tags`):
  значения обрезаются по пробелам и сравниваются с нормализованным `endpoint.tag` строго как
  строки, включая регистр; имя провайдера и базовый slug не учитываются (`a` не совпадает с
  `a/q`). Все прежние фильтры продолжают действовать, непустой include является разрешённым
  списком, exclude имеет приоритет при конфликте, а настроенные теги, отсутствующие в ответе API
  (включая пустой ответ), показываются отдельной диагностикой и остаются в настройках до явного
  удаления. Прежнее поведение `provider_matches` не изменено и работает независимо. CLI-списки
  заменяют соответствующий эффективный список настроек; флаги `--include-endpoint-tag` и
  `--exclude-endpoint-tag` можно повторять, значения до и после имени команды объединяются в
  порядке аргументов;
- эффективная цена входа/выхода за токен (с учётом `discount`, отображается за миллион токенов);
- поддержка tool calling (`"tools"` в `supported_parameters`), reasoning (`reasoning` /
  `include_reasoning` / `reasoning_effort`);
- размер контекста (`context_length`);
- обязательные поддерживаемые параметры (`require_parameters`);
- квантизация: точный список `quantizations` (например `fp8`, `fp16`, `int4`; `unknown` — значение
  самого API) и независимый минимум бит `min_quantization_bits` (0 = отключено). Распознаются
  только точные метки белого списка после обрезки пробелов и приведения регистра: `fp32`;
  `fp16`/`bf16`; `fp8`/`mxfp8`/`int8`/`q8`; `fp6`/`int6`/`q6`;
  `fp4`/`mxfp4`/`nvfp4`/`int4`/`q4`; `int3`/`q3`; `int2`/`q2`. Разрядность не угадывается по
  цифрам, имени провайдера, тегу или модели; смешанные/неизвестные форматы остаются
  неизвестными. При `min_quantization_bits > 0` неизвестные форматы исключаются, если явно не
  задано `allow_unknown_quantization = true`, а известные ниже минимума исключаются всегда. FP8 и
  INT8 равны только по числу бит, не по качеству; точное сопоставление сохранено. Оба фильтра
  независимы и накапливают причины исключения; допускается любой целый минимум ≥ 0 (значения
  выше 32 предупреждают о пустом результате). Локальные фильтры не ограничивают маршрут Auto;
- доступность endpoint'а: по умолчанию endpoint'ы со `status != 0` пропускаются; чтобы включить
  их, задайте `include_unavailable = true`;
- политика хранения данных/ZDR в публичном ответе endpoints **отсутствует**, поэтому такой фильтр
  не реализован.

Сортировка: `name`, `input` (цена входа), `output` (цена выхода), `request_cost` (по умолчанию),
`priority` (сначала `preferred_providers`, затем расчётная стоимость), `cache_read` и `cache_write`
(эффективный тариф чтения / стандартной записи кеша; неизвестные цены в конце). Расчётная
стоимость типового запроса использует `cost.input_tokens` и `cost.output_tokens` (по умолчанию
10 000 / 2 000), необязательные доли `cost.cache_read_percent` / `cost.cache_write_percent`
(по умолчанию 0 / 0; оставшийся вход оплачивается по обычной входной цене) и добавляет цену за
запрос, если API её сообщает. При положительной доле без нужного тарифа оценка неизвестна (`n/a`);
часовая ставка записи кеша показывается отдельно и не заменяет стандартную ставку записи.
Реальная стоимость может отличаться из-за reasoning-токенов, повышенных тарифов на длинный
контекст, изображений/аудио и других тарифов. `list-providers` не называет провайдера самым
быстрым или надёжным; uptime показывается только как данные API.

## Совместный выбор провайдера и reasoning effort

В OpenCode 2.2.6 один общий селектор variants на модель. Встроенные варианты (`Default`, `None`,
`Low`, `High`, `Max`, ...) строятся из `capabilities.reasoning` models.dev; для провайдера
OpenRouter они выражаются через `settings.reasoning.effort` / `enabled` / `max_tokens`. `Default`
означает отсутствие варианта и не передаёт ни reasoning effort, ни provider routing.
Пользовательские variants добавляются к встроенным; совпадающий id объединяется. Наши id всегда
начинаются с `Provider: ` и не пересекаются со встроенными (`low`, `high`, `max`, ...).

Проверено локальным capture-сервером и OpenCode CLI 2.2.6: вариант с
`"settings": {"reasoning": {"effort": "high"}}` и
`"body": {"provider": {"only": ["tag"], "allow_fallbacks": false}}` отправляет один запрос
`POST /api/v1/chat/completions` с правильными `model`, `provider.only`,
`provider.allow_fallbacks` и `reasoning.effort`. Поэтому инструмент пишет `settings.reasoning`
(нативный механизм OpenCode/OpenRouter), а не сырой `body.reasoning`.

### Режимы reasoning

```toml
[reasoning]
mode = "disabled"           # по умолчанию: поведение v0.1, reasoning не задаётся
default_effort = "high"     # для fixed
efforts = ["low", "high", "max"]  # для matrix
unsupported_policy = "skip" # skip | include_unknown | error
```

- `disabled` — прежние id `Provider: Venice` и прежние тела запросов; полная обратная совместимость.
- `fixed` — один вариант на endpoint с `default_effort`: `Provider: StepFun | High`,
  `Provider: Auto (OpenRouter) | High`.
- `matrix` — варианты на endpoint и каждый effort из `efforts`: `Provider: StepFun | Low`,
  `Provider: StepFun | High`, `Provider: StepFun | Max` и Auto-варианты. Неподдерживаемые
  комбинации не создаются.

Допустимые значения effort: `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`
(`xhigh` отображается как `XHigh`). Дубликаты удаляются с сохранением порядка; пустой список
`efforts` запрещён валидатором (для отключения используйте `mode = "disabled"`).

### Поддержка возможностей endpoint'ов

Используются публичные метаданные модели (`GET /api/v1/models` → `reasoning.supported_efforts`,
`mandatory`, `default_effort`, ...) и `supported_parameters` endpoint'а:
`supported` (подтверждено), `unsupported` (подтверждено отсутствует), `unknown` (метаданных нет).
Запрошенный effort не подменяется другим значением, провайдер не переключается незаметно.
`unsupported_policy`:

- `skip` (по умолчанию) — пропускать неподдерживаемые/неизвестные комбинации с предупреждениями;
- `include_unknown` — генерировать варианты при неизвестной поддержке (но не при подтверждённом
  отсутствии);
- `error` — завершить обновление этой модели с ошибкой (код 1), не меняя её конфигурацию/state.

`none` передаётся как `reasoning.effort = "none"`; для моделей с `mandatory: true` он не
используется. Если каталог моделей недоступен при включённом reasoning, затронутые модели
завершаются безопасно, сохраняя прежние варианты. Auto-варианты с reasoning добавляют
`provider.require_parameters = true`; ограничение Auto: локальные фильтры инструмента
(`include_providers`, `exclude_providers`, `include_endpoint_tags`, `exclude_endpoint_tags`,
`min_context`, `max_providers`) не передаются в OpenRouter и не действуют на Auto-маршрутизацию.

## Ограничения, избранные провайдеры и настройки моделей

- `min_providers = N` — после фильтров, проверки reasoning и ограничений должно остаться не менее
  N выбранных endpoint'ов. Иначе управляемые варианты провайдеров (включая управляемый Auto) не
  генерируются, а ранее управляемые варианты для выбранных endpoint'ов и Auto удаляются. В
  публичном preview решения получают `min_providers_not_met` с фактическим числом выбранных
  провайдеров и требуемым минимумом; варианты, исключённые фильтрами, reasoning или другими
  ограничениями, сохраняют свою причину, существующие endpoint'ы не объявляются исчезнувшими, а
  пользовательские варианты сохраняются.
- `max_providers = N` — не более N endpoint'ов после фильтрации, проверки reasoning и сортировки
  (`0` = без ограничения; отрицательные значения запрещены). Auto не считается; разные endpoint'ы
  одного провайдера считаются отдельно. При равной стоимости порядок детерминированный (имя
  провайдера и tag). Если `max_providers < min_providers` — конфликт ограничений, модель не
  изменяется, код возврата 1.
- `max_variants = M` — лимит генерируемых управляемых вариантов на модель, включая Auto
  (`0` = без ограничения). Пользовательские варианты не удаляются. Встроенные варианты OpenCode
  инструменту не видны и не учитываются. Усечение детерминированное (порядок endpoint'ов, затем
  effort'ов, Auto последними) с предупреждением и списком удалённых id. Варианты избранных
  `always_include_providers` обязательны: если они не помещаются в `max_variants` или усечение
  нарушает `min_providers` — конфликт без изменений. Если итоговый список с пользовательскими
  вариантами превышает `max_variants`, выводится предупреждение; при размере > 12 выводится
  предупреждение о возможной проблеме отображения в селекторе OpenCode Desktop.
- `always_include_providers` — избранные endpoint'ы, резервирующие место внутри `max_providers`.
  Они не обходят `include_providers`/`exclude_providers`, фильтры контекста/цены/tools/reasoning и
  проверку reasoning; дубликаты не создаются; при недоступности/исключении выводится причина, при
  превышении `max_providers` — конфликт без изменений.

Различия списков: `filters.include_providers` — разрешённый список по шаблонам; `exclude_providers` —
запрещённый по шаблонам (имеет приоритет); `filters.include_endpoint_tags` — точный разрешённый
список полных тегов (пусто = все); `filters.exclude_endpoint_tags` — точный запрещённый список
полных тегов (имеет приоритет над include и избранными); `preferred_providers` — приоритет для
`sort = "priority"`; `always_include_providers` — резервирование мест для избранных endpoint'ов.

### Индивидуальные настройки моделей

`[model_overrides."<ключ-модели-или-api-id>"]` переопределяет `max_providers`, `max_variants`,
`sort`, `include_providers` (верхнеуровневый алиас или внутри `.filters`, но не оба места сразу),
`exclude_providers`, `preferred_providers`, `always_include_providers`, `.filters` (включая
`include_endpoint_tags`, `exclude_endpoint_tags`, `min_quantization_bits = 0` и
`allow_unknown_quantization = false`, явно отменяющие унаследованные списки/ограничения),
`.cost`, `.routing`, `.reasoning`. Неуказанные поля наследуются.
Списки при явном указании **заменяют** глобальные; пустой список `[]` очищает глобальный список
(например, `exclude_providers = []`, `include_endpoint_tags = []` или
`always_include_providers = []`). CLI-флаги точных тегов заменяют соответствующий эффективный
список после override модели; пустое значение флага (`--include-endpoint-tag ""`) явно очищает
список. `reasoning.efforts = []` запрещён. Неизвестные ключи и неверные типы отклоняются
валидатором; конфликт двух записей, совпавших с ключом конфигурации и API id, даёт ошибку.

Порядок конвейера: глобальные настройки → override модели → получение endpoint'ов и метаданных
модели → нормализация → include/exclude провайдеров и точных тегов, обязательные фильтры →
проверка reasoning → сортировка →
резервирование избранных → `max_providers` → генерация вариантов провайдеров → Auto-варианты →
`max_variants` → проверка конфликтов с пользовательскими вариантами и ограничениями → план →
блокировка/бэкап/атомарная запись/state.

### Диагностика CLI и готовые примеры

- `list-providers --model ID --explain` (и `--json`) показывает причины исключения, выбор после
  `max_providers`, избранные endpoint'ы, поддержку reasoning по усилиям и количество вариантов.
- `update --dry-run --diff` показывает количество выбранных endpoint'ов, reasoning- и
  Auto-вариантов, добавляемые/изменяемые/удаляемые варианты, причины пропуска избранных и
  конфликты ограничений. `status` показывает режим reasoning, лимиты и model overrides.

Примеры конфигураций (аналогично English README):

1. **Совместимость с v0.1.0** — не задавать `[reasoning]` (или `mode = "disabled"`).
2. **Бюджетное агентное программирование**: `sort = "request_cost"`, `min_providers = 2`,
   `max_providers = 6`, `max_variants = 12`, `filters.min_context = 524288`,
   `require_tools = true`, `require_reasoning = true`.
3. **Фиксированный High**: `mode = "fixed"`, `default_effort = "high"`.
4. **Matrix High и Max**: `mode = "matrix"`, `efforts = ["high", "max"]`, `max_variants = 10`.
5. **Автовыбор дешёвых endpoint'ов**: `sort = "request_cost"`, `max_providers = 5`.
6. **Сохранить Fireworks Spot**: `always_include_providers = ["fireworks/spot"]`.
7. **Индивидуальные настройки моделей**: секции `[model_overrides."model"]`, `.filters`,
   `.reasoning` с переопределением `max_providers`, `always_include_providers`, `min_context`,
   `mode`/`efforts`.

Целевая конфигурация из задания (DeepSeek V4.1 Flash 1214, бюджетные endpoint'ы, сохранение
Fireworks Spot, fixed High) поддерживается без ручного перечисления провайдеров.

## Резервное копирование и восстановление

- Резервная копия создаётся перед каждым изменением конфигурации (и командой `backup`).
- Расположение: `%LOCALAPPDATA%\opencode-provider-sync\backups\<id-цели>\` в Windows или
  `$XDG_STATE_HOME/opencode-provider-sync/backups/<id-цели>/` в POSIX (каталог `0700`, файлы
  `0600`, где поддерживается).
- Имя файла содержит дату и время; рядом лежит `.meta.json` с SHA-256, размером, целью,
  причиной, схемой, признаком наличия state и снимком state владения. По умолчанию хранятся
  последние 10 копий (`backups.keep`). Проверка сверяет поля манифеста, цель, схему, признак
  state, размеры и хеши конфигурации и state владения с фактическими файлами. Списки копий
  показывают причину из манифеста только для проверенных штатных значений (`manual`,
  `pre-update`, `pre-restore`); для недостоверных манифестов и неизвестных причин используются
  нейтральные обозначения без изменения сохранённой копии или манифеста.
- Новая копия **не создаётся** только тогда, когда самая новая проверенная копия совпадает и по
  конфигурации, **и** по state владения. Та же конфигурация с другим state создаёт отдельную
  копию; автоматическая копия никогда не переписывает ранее созданную ручную копию, её манифест
  или state.
- Очистка удаляет только проверенные собственные копии этой цели, которые также пригодны для
  восстановления (строгая проверка манифеста, цели, state и JSONC OpenCode), и только после
  успеха операции. Аварийные копии повреждённого документа сохраняются и помечаются как
  непригодные для restore в `restore --list`/`backup --list`, но не засчитываются в `keep` и не
  вытесняют пригодную копию; при `keep=1` повреждённая, неразбираемая или неудачная новая копия
  не удаляет последнюю пригодную. Посторонние файлы, файлы с недостоверным манифестом и копии, на
  которые ссылается незавершённое восстановление, сохраняются. При наличии маркера восстановления
  автоматическая очистка не выполняется.
- `restore` проверяет манифест, схему, цель, конфигурацию и сохранённый state владения,
  валидирует копию как корректный JSONC OpenCode, показывает diff с редактированием секретов
  при `--diff`, требует `--yes` в неинтерактивном режиме, создаёт страховочную копию текущей
  пары конфигурация/state и восстанавливает соответствующий state. Успех сообщается только после
  подтверждения обеих частей пары; одного совпадения JSONC недостаточно, поэтому смешанная пара
  восстанавливает ожидаемый state. Повреждённая, несогласованная или непригодная для
  восстановления копия отклоняется без изменения рабочей пары. `restore --latest` выбирает только
  самую новую копию; если она непригодна, команда выдаёт понятную ошибку с предложением
  `restore --list` и явного выбора проверенного имени вместо молчаливого пропуска.
- Старая (legacy) копия без достоверного признака `state_present` не переносит прежнее
  владение: восстановление другого документа сбрасывает владение удалением текущего state и
  сохраняет исходную пару config/state в страховочной копии; если текущий state нельзя безопасно
  сбросить, восстановление останавливается до записи. Если конфигурация уже совпадает, legacy
  restore остаётся no-op. После сброса следующий update считает восстановленные варианты
  пользовательскими, так как подтверждения владения нет.
- Незавершённый маркер восстановления блокирует обычные update. Сообщение указывает на
  `restore --list` с теми же аргументами `--config`/`--settings` и на явное восстановление по
  имени проверенной копии (`restore <backup-name> --config ... --yes` с той же целью и
  настройками). Если пригодной проверенной копии нет либо текущий state владения недостоверен и
  для восстановления его пришлось бы заменить или удалить, сообщение говорит, что восстановление
  остаётся заблокированным и требует ручной проверки конфигурации, state владения и маркера
  восстановления, вместо обещания успешного restore. Отдельной CLI-команды «принять текущий
  файл» нет, удаление маркера не предлагается; полноценный автоматический протокол аварийного
  восстановления в этот выпуск не входит.
- Резервные копии не зашифрованы и могут содержать чувствительные данные, включая API-ключи и
  другие учётные данные из конфигурации OpenCode. Не помещайте их в Git, общедоступные каталоги
  или облачные сервисы; защищайте каталог данных пользователя и диск.

## Кеширование, offline и сетевые ошибки

- Ответы API кешируются по ресурсам в `%LOCALAPPDATA%\opencode-provider-sync\cache` (или
  `$XDG_CACHE_HOME/opencode-provider-sync`). В кеше только публичные данные API.
- TTL по умолчанию — 6 часов (`cache.ttl_hours`). Свежий кеш используется без сетевых запросов;
  `--no-cache` отключает чтение и запись кеша.
- `update --refresh` обходит свежую запись кеша, выполняет проверенные GET-запросы и обновляет
  кеш и его время только после успешного проверенного ответа. Неудачное обновление сохраняет
  прежний снимок и время и не выдаёт старые данные за свежие. `--refresh` нельзя сочетать с
  `--offline`; `--dry-run` / `--no-cache` выполняют запрос без записи в кеш.
- `--offline` не выполняет сетевых запросов. Со свежим кешем работает обычный режим.
  **Устаревший** кеш используется для обновлений только при явном разрешении
  (`--allow-stale-cache` или `cache.allow_stale_updates = true`); иначе модель пропускается, а
  существующие варианты сохраняются. Явный `--offline` сохраняет семантику снимка; откат к
  устаревшему каталогу после сетевой ошибки не считается достоверным для зависимых моделей
  `--free-only` и reasoning — их варианты и владение сохраняются без удаления и замены.
- Запросы разрешены только к `https://openrouter.ai`, имеют тайм-ауты, ограничение размера
  ответа и параллельности (`network.max_concurrency`), повторяются с exponential backoff и
  jitter при тайм-аутах/сетевых ошибках/HTTP 408/429/5xx, поддерживают `Retry-After`.

## Автоматическое обновление

Автоматические обновления опциональны и никогда не устанавливаются без согласия.

- `opencode-provider-sync install-schedule` — запрашивает подтверждение; для автоматизации
  используйте `--yes`, время — `--time HH:MM`, имя — `--task-name NAME`, предпросмотр —
  `--dry-run`. Повторный запуск идемпотентно обновляет уже зарегистрированную задачу.
- Windows: создаётся задача Task Scheduler для текущего пользователя, запускающая
  `opencode-provider-sync update --yes --quiet --config <выбранный конфиг>` ежедневно в 08:00 по
  локальному времени. Права администратора и сохранение пароля пользователя не требуются. Задача
  выполняется от текущего пользователя с типом входа **Interactive** и уровнем
  **LeastPrivilege**. Установщик может добавить её через `install.ps1 -WithSchedule`.
- Linux: добавляется помеченная строка в crontab; macOS: создаётся `launchd` LaunchAgent в
  `~/Library/LaunchAgents`.
- `uninstall-schedule` удаляет задачу (повторное удаление — успешная операция без изменений);
  `status` показывает состояние и путь к журналу автоматических обновлений.
- Запланированный запуск сохраняет все проверки безопасности: блокировку, валидацию, резервную
  копию, обнаружение конфликтов, запрет удаления по устаревшему кешу без разрешения и отсутствие
  интерактивных запросов (`--yes`).

### Надёжность планировщика Windows

`install-schedule` использует командлеты ScheduledTasks из Windows PowerShell 5.1
(`Register-ScheduledTask`, `Get-ScheduledTask`, `Unregister-ScheduledTask`) со статическими
скриптами и передачей значений через переменные окружения (без интерполяции в команду и без
возможности внедрения команд). `--dry-run` не изменяет систему. Параметры создаваемой задачи по
умолчанию:

| Параметр | Значение | Назначение |
| --- | --- | --- |
| LogonType | Interactive | Запуск только при входе текущего пользователя; пароль не хранится, права администратора не нужны |
| RunLevel | LeastPrivilege | Без повышения прав |
| StartWhenAvailable | `true` | Пропущенный ежедневный запуск выполняется после включения компьютера и входа пользователя |
| WakeToRun | `false` | Компьютер не пробуждается специально для обновления |
| DisallowStartIfOnBatteries | `false` | Запуск разрешён при питании от аккумулятора |
| StopIfGoingOnBatteries | `false` | Обновление может завершиться после перехода на аккумулятор |
| MultipleInstances | `IgnoreNew` | Параллельные запуски не создаются; файловая блокировка также защищает изменения |
| ExecutionTimeLimit | `PT15M` | Через 15 минут Task Scheduler останавливает выполнение |
| RestartOnFailure | 3 попытки с интервалом `PT5M` | Неуспешный запуск (ненулевой код завершения) повторяется до 3 раз с интервалом 5 минут |

**Пропущенные запуски и ограничения интерактивного режима:** задача с интерактивным входом не
выполняется, пока пользователь не вошёл в Windows (например, до первого входа или на машине без
активного сеанса). Пропущенный запуск произойдёт после следующего входа пользователя; Windows
может задержать его на короткое время в зависимости от нагрузки и политики планировщика. Это не
служба, и компьютер не пробуждается. Задачи, установленные предыдущими версиями, нужно
перерегистрировать командой `opencode-provider-sync install-schedule --yes`, чтобы применить
новые параметры.

**Ограничение времени и повторы:** если запуск превышает 15 минут, Task Scheduler завершает
процесс. ОС освобождает файловую блокировку, атомарная запись оставляет либо старую, либо
проверенную новую конфигурацию (никогда не частичный файл), а резервная копия, созданная перед
записью, сохраняется. Оставшийся временный или lock-файл безопасен и игнорируется следующим
запуском. Временные ошибки сети/API дают ненулевой код завершения (1), что запускает ограниченные
повторы Task Scheduler (3 раза через 5 минут); успешное обновление и отсутствие изменений
возвращают 0 и не повторяются. Сетевые повторы (`network.retries`) независимы и тоже ограничены.

### Постоянный журнал автоматических обновлений

Каждый запуск `update` без `--dry-run` (включая автоматические) добавляет запись в:

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\logs\scheduled-update.log`
- Linux/macOS: `$XDG_STATE_HOME/opencode-provider-sync/logs/scheduled-update.log`
- При `OPENCODE_PROVIDER_SYNC_HOME`: `<home>/logs/scheduled-update.log`

Запись содержит дату и время начала и завершения с часовым поясом, версию программы, результат,
код завершения, продолжительность, число обработанных моделей, количество добавленных, изменённых
и удалённых вариантов, сообщение об отсутствии изменений, информацию об использовании кеша
(`cache-fresh`/`cache-stale`/`network`), путь цели, предупреждения и ошибки. Журнал проходит ту же
редакцию секретов, что и остальные логи: API-ключи, токены, пароли, заголовки авторизации и
содержимое конфигурации не записываются. `--quiet` подавляет только консольный вывод, но не
файловый журнал. `--dry-run` не создаёт и не изменяет журнал.

Журнал ротируется автоматически: по умолчанию максимальный размер 1 MiB
(`logging.scheduled_max_bytes`) и 3 архивных файла (`logging.scheduled_backup_count`, имена
`scheduled-update.log.1` ... `.3`). Старые архивы удаляются, поэтому журнал не растёт бесконечно.
В Windows задача пишет в тот же файл; cron/launchd перенаправляют консольные потоки в `/dev/null`,
чтобы не создавать второй неограниченный журнал. `status` выводит путь к журналу и результат
последнего запуска (`finished=..., result=..., exit_code=...`).

## Модель безопасности

Подробности — в [SECURITY.md](SECURITY.md). Кратко:

- Сетевые запросы только к официальным HTTPS-endpoint'ам OpenRouter; редиректы на другие хосты
  отклоняются; TLS-сертификаты проверяются.
- API-ключи не читаются, не требуются, не хранятся и не передаются для запросов метаданных.
  Содержимое конфигурации не покидает ваш компьютер. Авторизация запросов к моделям
  обеспечивается OpenCode, а не этим инструментом.
- Данные API считаются недоверенными: строгая валидация, ограничения размера, без `eval`/`exec`.
- Изменяются только варианты, принадлежащие инструменту; неизвестное владение = пользовательский
  вариант.
- State владения строго разбирается для обновлений и резервных копий: дубли ключей, относительные
  или чужие цели, некорректные spec/tag отклоняются; для владения нужны идентификатор и структура
  pin/settings, которые действительно может создать генератор (обязательный префикс `Provider: `,
  единственный pin, совпадающий с tag, булев `allow_fallbacks`, согласованные reasoning/Auto и
  метка pin, не совпадающая без учёта регистра с зарезервированной меткой Auto).
  Ручной вариант не считается управляемым только из-за похожего на pin тела; недостоверный state
  не затирается, а его диагностика не цитирует недоверенные идентификаторы вариантов. Расчёт
  использует измеренные байты снимков config/state, а конфликт alias-ключа с запрошенным ID API
  модели отклоняется до сетевого запроса и записи.
- Транзакционная запись: блокировка, проверка изменений, проверенная резервная копия, атомарная
  замена, откат при сбое сохранения state.
- TOML-настройки инструмента (стандартный путь, `--settings` или реальный путь из переданной
  `FileVersion`) и целевая конфигурация отклоняются до открытия конфликтующих журналов, ротации
  журналов, захвата конфликтующих блокировок и изменения служебных файлов, если любой из путей
  совпадает (нормализованные/реальные пути, `samefile`) с целью, ownership state, last_target,
  lock-файлами цели/каталога копий, recovery marker, настроенным журналом или
  `scheduled-update.log` и его ротациями. Если после
  подтверждённого update/restore не удалось запомнить последнюю цель, успешный статус и код
  завершения сохраняются, а вместо сокрытия ошибки выводится безопасное предупреждение.
- `--dry-run` ничего не пишет: ни конфигурацию, ни резервные копии, ни state, ни кеш, ни лог-файл.
- Секреты, ссылки `{env:...}`/`{file:...}` и управляющие символы скрываются в предпросмотре,
  ошибках, журналах и diff, включая постоянный ротируемый `scheduled-update.log`. Diff показывает
  поля варианта только при подтверждённом владении для соответствующей стороны сравнения, а
  публичные решения предпросмотра не раскрывают идентификаторы чужих вариантов, сохраняя
  информативность для подтверждённых; повреждённые манифесты и HTTP-ошибки раскрывают только
  безопасные поля/коды.
- Без прав администратора; установщик не меняет политику выполнения PowerShell; фоновые задачи —
  только по согласию; журналы автоматических обновлений ограничены размером и числом архивов.

## Известные ограничения

- Расчётная стоимость учитывает настроенные доли чтения/записи кеша и опубликованные стандартные
  тарифы кеша, но не reasoning-токены, часовую запись кеша, повышенные тарифы длинного контекста и
  другие тарифы; это только оценка для сортировки/отображения.
- Публичный API OpenRouter не отдаёт политику хранения/ZDR для конкретного endpoint.
- Модели-маршрутизаторы, `:batch` и некоторые алиасы (`~...`), возвращающие пустой список
  `endpoints` (например, `openrouter/auto`), не получают вариантов; выводится предупреждение,
  существующие варианты сохраняются. Такие модели считаются пропущенными, а не критической
  ошибкой.
- Отображаемые имена провайдеров берутся из API; если провайдер сменил имя, старый управляемый
  вариант удаляется и создаётся новый (владение отслеживается по id).
- OpenCode обычно перезагружает конфигурацию автоматически; если варианты не появились сразу,
  перезапустите/перезагрузите OpenCode. Инструмент никогда не завершает процессы OpenCode.
- Резервные копии не зашифрованы и могут содержать чувствительные данные (включая API-ключи);
  защищайте каталог данных пользователя и диск.
- Автоматические обновления в Windows требуют интерактивного входа пользователя (пароль не
  хранится, права администратора не нужны); пропущенный запуск может начаться с задержкой после
  входа, компьютер не пробуждается. Выполнение ограничено 15 минутами и при ненулевом коде
  завершения повторяется не более 3 раз с интервалом 5 минут.
- Живые тесты выполнялись на Windows 11 / Python 3.12; поведение Linux/macOS покрыто
  mock-тестами в CI; поддерживаемые версии Python смотрите в матрице CI.

## Решение распространённых проблем

| Симптом | Что проверить |
| --- | --- |
| Найдено несколько конфигураций / «Refusing to choose silently» | Запустите `discover`, затем `--config PATH`, интерактивный выбор или `config_path` в настройках. После первого успешного `update --config` цель запоминается. |
| `update` ничего не делает | Нет настроенных моделей OpenRouter или все отфильтрованы (`min_providers`/фильтры/исключения). Проверьте `discover`, `list-models`, `list-providers --model ...`, запустите с `--verbose`. |
| HTTP 429 / тайм-ауты | Увеличьте `network.timeout_seconds`, `network.retries`, `network.backoff_max_seconds` или уменьшите `network.max_concurrency`; свежий кеш может использоваться автоматически. |
| Offline-обновление пропущено | Кеш устарел. Дождитесь сети или явно укажите `--allow-stale-cache` (осторожно: устаревшие данные могут удалить варианты). |
| Вариантов нет в OpenCode | Убедитесь, что `validate` возвращает OK, `status` показывает варианты, `opencode --version` >= 2.2.6; перезапустите OpenCode; проверьте наличие `providers.openrouter.models.<model>.variants`. |
| Предупреждение о конфликте имён | Пользовательский вариант имеет тот же id, что и вариант провайдера. Он не перезаписывается; переименуйте/удалите свой вариант, если хотите, чтобы инструмент управлял этим id. |
| Восстановление отклонено | Копия не прошла проверку целостности/содержимого или `restore` запущен неинтерактивно без `--yes`. Смотрите `restore --list` и текст ошибки. |
| Команда `opencode-provider-sync` не найдена | Откройте новый терминал после установки или добавьте `%LOCALAPPDATA%\opencode-provider-sync\bin` / `~/.local/bin` в `PATH`. |
| Задача расписания не работает | Проверьте `status` (состояния «установлена»/«не установлена» и ошибки доступа различаются) и `scheduled-update.log` в каталоге логов инструмента (путь выводит `status`). В Windows задача выполняется интерактивно от текущего пользователя после входа и требует тот же профиль. После обновления версии повторно выполните `install-schedule --yes`, чтобы применить новые параметры задачи. |
| Журнал автоматических обновлений отсутствует | Журнал пишут только запуски `update` без `--dry-run`; `--dry-run` ничего не пишет. Проверьте путь в `status` и права на запись; ошибка записи журнала не прерывает обновление. |
| `status` показывает `status unavailable (Access denied ...)` | Планировщик отказал в доступе к задаче/пользователю; запустите от того же пользователя, который ставил задачу, и проверьте права Task Scheduler. Такие ошибки больше не маскируются под «not installed». |

## Разработка и тестирование

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\pytest.exe -q
.\.venv\Scripts\ruff.exe check src tests
.\.venv\Scripts\ruff.exe format --check src tests
.\.venv\Scripts\mypy.exe src
```

Опциональный интеграционный тест с реальным публичным API (только GET, без ключа, без
пользовательской конфигурации):

```powershell
$env:OPENCODE_PROVIDER_SYNC_RUN_INTEGRATION='1'
.\.venv\Scripts\pytest.exe tests\test_integration_openrouter.py -q
```

CLI-проверки выполняются без GUI-extras и исключают `tests/gui`; полные GUI-проверки используют
отдельное окружение с `.[dev,gui,gui-test]`:

```powershell
python -m venv .venv-gui
.\.venv-gui\Scripts\python.exe -m pip install -e ".[dev,gui,gui-test]"
$env:QT_QPA_PLATFORM = "offscreen"
$env:PYTEST_QT_API = "pyside6"
.\.venv-gui\Scripts\python.exe -m pytest -q -m "not integration"
```

Тесты используют mock-ответы API и изолированные временные домашние каталоги; они никогда не
изменяют реальную конфигурацию OpenCode и не устанавливают реальные задачи расписания.

## Сообщения об ошибках и уязвимостях

- Ошибки и предложения: создайте issue на
  <https://github.com/tama18101971/opencode-provider-sync/issues>, используя синтетическую
  конфигурацию и не прикладывая секреты, API-ключи, cookies, session tokens или персональные пути.
- Уязвимости безопасности: следуйте [SECURITY.md](SECURITY.md) и сообщайте приватно, не открывая
  публичный issue с деталями эксплуатации или реальными файлами конфигурации.

## Лицензия и upstream

MIT License. Оригинальный проект: Copyright (c) 2026 Arnaud Mathier
(<https://github.com/Arnaud-Mat/opencode-openrouter-providers>); изменения форка: Copyright (c) 2026
opencode-provider-sync contributors. См. [LICENSE](LICENSE) и [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).
