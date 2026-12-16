# opencode-provider-sync

Безопасный менеджер **вариантов выбора провайдера OpenRouter** для **OpenCode 2.2.6+**.

Инструмент определяет, какие upstream-провайдеры (endpoint'ы) обслуживают настроенные вами
модели OpenRouter, и поддерживает в конфигурации OpenCode по одному варианту (variant) на
каждого провайдера. В селекторе вариантов модели OpenCode появляются конкретные провайдеры и
`Auto (OpenRouter)`.

Это улучшенный самостоятельный форк проекта
[Arnaud-Mat/opencode-openrouter-providers](https://github.com/Arnaud-Mat/opencode-openrouter-providers)
(MIT). Форк ориентирован на актуальный формат конфигурации OpenCode v2, безопасность
конфигурации, защиту от сетевых сбоев и предсказуемую работу в Windows 11 (также поддерживаются
Linux и macOS).

> English version: [README.md](README.md)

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
  используется.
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
| `list-providers --model ID` | Провайдеры/endpoint'ы модели: цены, квантизация, оценка стоимости, tools/reasoning |
| `update` | Рассчитать и применить варианты провайдеров для выбранных настроенных моделей |
| `status` | Цель, валидность конфигурации, состояние владения, резервные копии, кеш, расписание |
| `validate` | Проверить конфигурацию OpenCode (JSONC + структурные проверки) |
| `backup [--list]` | Создать резервную копию сейчас (или показать список) |
| `restore [BACKUP] [--latest] [--list]` | Проверить целостность и восстановить копию (`--dry-run`, `--diff`, `--yes`) |
| `install-schedule` | Установить опциональное ежедневное обновление (подтверждение или `--yes`) |
| `uninstall-schedule` | Удалить запланированное обновление |

Общие параметры: `--config PATH`, `--settings PATH`, `--sort {name,input,output,request_cost,priority}`,
`--exclude-provider PATTERN` (можно повторять), `--dry-run`, `--diff`, `--offline`, `--no-cache`,
`--allow-stale-cache`, `--verbose`, `--quiet`, `--yes`, `--lock-timeout SECONDS`, `--help`,
`--version`.

Параметры `update`/`list-models`: `--model ID` (можно повторять), `--free-only`,
`--exclude-model PATTERN`; для `update` также `--add-missing`.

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
- `routing.allow_fallbacks = true` заменяет `allow_fallbacks: false` на мягкую привязку.
- `routing.include_auto_variant = false` убирает `Provider: Auto (OpenRouter)`.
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

Если у модели стало меньше провайдеров, варианты инструмента для исчезнувших провайдеров
удаляются. Если модель вернула HTTP 404 (модель больше не существует), варианты инструмента для
неё удаляются, а пользовательские варианты остаются. Пустой, битый или частичный ответ,
таймауты и сетевые ошибки **никогда** не приводят к удалению вариантов: модель пропускается, а
причина выводится в лог.

## Собственная конфигурация инструмента

Настройки инструмента хранятся в отдельном TOML-файле (никогда не внутри конфигурации OpenCode):

- Windows: `%LOCALAPPDATA%\opencode-provider-sync\config.toml`
- Linux/macOS: `$XDG_CONFIG_HOME/opencode-provider-sync/config.toml` (или `~/.config/...`)
- Или укажите `--settings PATH`. Переменная `OPENCODE_PROVIDER_SYNC_HOME` переопределяет весь
  каталог инструмента (удобно для тестов/portable-режима).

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
lock_timeout_seconds = 10.0

[filters]
# min_context = 32000
# max_input_price_per_million = 2.0
# max_output_price_per_million = 10.0
require_tools = false
require_reasoning = false
require_parameters = []
quantizations = []
include_unavailable = false
include_providers = []

[cost]
input_tokens = 10000
output_tokens = 2000

[routing]
allow_fallbacks = false
include_auto_variant = true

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

[schedule]
time = "08:00"
task_name = "OpenCodeProviderSync"
```

### Фильтрация и сортировка

Фильтры используют только данные публичного API OpenRouter, ничего не выдумывается:

- имя провайдера / тег endpoint'а (`include_providers`, `exclude_providers`);
- эффективная цена входа/выхода за токен (с учётом `discount`, отображается за миллион токенов);
- поддержка tool calling (`"tools"` в `supported_parameters`), reasoning (`reasoning` /
  `include_reasoning` / `reasoning_effort`);
- размер контекста (`context_length`);
- обязательные поддерживаемые параметры (`require_parameters`);
- квантизация (`quantizations`, например `fp8`, `fp16`, `int4`; `unknown` — значение самого API);
- доступность endpoint'а: по умолчанию endpoint'ы со `status != 0` пропускаются; чтобы включить
  их, задайте `include_unavailable = true`;
- политика хранения данных/ZDR в публичном ответе endpoints **отсутствует**, поэтому такой фильтр
  не реализован.

Сортировка: `name`, `input` (цена входа), `output` (цена выхода), `request_cost` (по умолчанию),
`priority` (сначала `preferred_providers`, затем расчётная стоимость). Расчётная стоимость
типового запроса использует `cost.input_tokens` и `cost.output_tokens` (по умолчанию 10 000 /
2 000) и добавляет цену за запрос, если API её сообщает. Реальная стоимость может отличаться из-за
кеширования, reasoning-токенов, повышенных тарифов на длинный контекст, изображений/аудио и
других тарифов. `list-providers` не называет провайдера самым быстрым или надёжным; uptime
показывается только как данные API.

## Резервное копирование и восстановление

- Резервная копия создаётся перед каждым изменением конфигурации (и командой `backup`).
- Расположение: `%LOCALAPPDATA%\opencode-provider-sync\backups\<id-цели>\` в Windows или
  `$XDG_STATE_HOME/opencode-provider-sync/backups/<id-цели>/` в POSIX (каталог `0700`, файлы
  `0600`, где поддерживается).
- Имя файла содержит дату и время; рядом лежит `.meta.json` с SHA-256, размером, целью,
  причиной и снимком state владения. По умолчанию хранятся последние 10 копий (`backups.keep`).
- Если содержимое конфигурации совпадает с самой новой копией, новая копия **не создаётся**
  (при необходимости обновляется снимок state в манифесте).
- `restore` проверяет манифест и SHA-256, валидирует копию как корректный JSONC OpenCode,
  показывает diff с редактированием секретов при `--diff`, требует `--yes` в неинтерактивном
  режиме, создаёт страховочную копию текущей конфигурации и восстанавливает соответствующий
  state. Повреждённая копия отклоняется без изменения конфигурации.
- Резервные копии могут содержать секреты. Не помещайте их в Git, общедоступные каталоги или
  облачные сервисы.

## Кеширование, offline и сетевые ошибки

- Ответы API кешируются по ресурсам в `%LOCALAPPDATA%\opencode-provider-sync\cache` (или
  `$XDG_CACHE_HOME/opencode-provider-sync`). В кеше только публичные данные API.
- TTL по умолчанию — 6 часов (`cache.ttl_hours`). Свежий кеш используется без сетевых запросов;
  `--no-cache` отключает чтение и запись кеша.
- `--offline` не выполняет сетевых запросов. Со свежим кешем работает обычный режим.
  **Устаревший** кеш используется для обновлений только при явном разрешении
  (`--allow-stale-cache` или `cache.allow_stale_updates = true`); иначе модель пропускается, а
  существующие варианты сохраняются.
- Запросы разрешены только к `https://openrouter.ai`, имеют тайм-ауты, ограничение размера
  ответа и параллельности (`network.max_concurrency`), повторяются с exponential backoff и
  jitter при тайм-аутах/сетевых ошибках/HTTP 408/429/5xx, поддерживают `Retry-After`.

## Автоматическое обновление

Автоматические обновления опциональны и никогда не устанавливаются без согласия.

- `opencode-provider-sync install-schedule` — запрашивает подтверждение; для автоматизации
  используйте `--yes`, время — `--time HH:MM`, имя — `--task-name NAME`, предпросмотр —
  `--dry-run`.
- Windows: создаётся задача Task Scheduler для текущего пользователя (`schtasks.exe`, без
  администратора), запускающая
  `opencode-provider-sync update --yes --quiet --config <выбранный конфиг>` ежедневно в 08:00 по
  локальному времени. Задача выполняется, когда пользователь вошёл в систему. Установщик может
  добавить её через `install.ps1 -WithSchedule`.
- Linux: добавляется помеченная строка в crontab; macOS: создаётся `launchd` LaunchAgent в
  `~/Library/LaunchAgents`. Логи пишутся в каталог логов инструмента (`scheduled-update.log`).
- `uninstall-schedule` удаляет задачу; `status` показывает её состояние.
- Запланированный запуск сохраняет все проверки безопасности: блокировку, валидацию, резервную
  копию, обнаружение конфликтов, запрет удаления по устаревшему кешу без разрешения и отсутствие
  интерактивных запросов (`--yes`).

## Модель безопасности

Подробности — в [SECURITY.md](SECURITY.md). Кратко:

- Сетевые запросы только к официальным HTTPS-endpoint'ам OpenRouter; редиректы на другие хосты
  отклоняются; TLS-сертификаты проверяются.
- API-ключи не читаются, не требуются, не хранятся и не передаются. Содержимое конфигурации не
  покидает ваш компьютер.
- Данные API считаются недоверенными: строгая валидация, ограничения размера, без `eval`/`exec`.
- Изменяются только варианты, принадлежащие инструменту; неизвестное владение = пользовательский
  вариант.
- Транзакционная запись: блокировка, проверка изменений, проверенная резервная копия, атомарная
  замена, откат при сбое сохранения state.
- `--dry-run` ничего не пишет: ни конфигурацию, ни резервные копии, ни state, ни кеш, ни лог-файл.
- Секреты редактируются в логах и diff.
- Без прав администратора; установщик не меняет политику выполнения PowerShell; фоновые задачи —
  только по согласию.

## Известные ограничения

- Расчётная стоимость не учитывает кеширование, reasoning-токены, повышенные тарифы длинного
  контекста и другие тарифы; это только оценка для сортировки/отображения.
- Публичный API OpenRouter не отдаёт политику хранения/ZDR для конкретного endpoint.
- Модели-маршрутизаторы, `:batch` и некоторые алиасы (`~...`), возвращающие пустой список
  `endpoints` (например, `openrouter/auto`), не получают вариантов; выводится предупреждение,
  существующие варианты сохраняются. Такие модели считаются пропущенными, а не критической
  ошибкой.
- Отображаемые имена провайдеров берутся из API; если провайдер сменил имя, старый управляемый
  вариант удаляется и создаётся новый (владение отслеживается по id).
- OpenCode обычно перезагружает конфигурацию автоматически; если варианты не появились сразу,
  перезапустите/перезагрузите OpenCode. Инструмент никогда не завершает процессы OpenCode.
- Резервные копии не зашифрованы; защищайте каталог данных пользователя и диск.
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
| Задача расписания не работает | Проверьте `status`; в Windows задача выполняется от текущего пользователя при входе в систему и требует тот же профиль. Логи — в каталоге логов инструмента. |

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

Тесты используют mock-ответы API и изолированные временные домашние каталоги; они никогда не
изменяют реальную конфигурацию OpenCode и не устанавливают реальные задачи расписания.

## Лицензия и upstream

MIT License. Оригинальный проект: Copyright (c) 2026 Arnaud Mathier
(<https://github.com/Arnaud-Mat/opencode-openrouter-providers>); изменения форка: Copyright (c) 2026
opencode-provider-sync contributors. См. [LICENSE](LICENSE) и [docs/UPSTREAM_AUDIT.md](docs/UPSTREAM_AUDIT.md).
