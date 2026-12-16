# Финальный протокол ручного тестирования: Windows Task Scheduler hardening

Дата: 2026-12-16. Версия: opencode-provider-sync 0.2.0. Источник: фактические результаты ручного
smoke test, предоставленные оператором. Персональные пути и имя пользователя не включены; пути
показаны через `%USERPROFILE%` и `%LOCALAPPDATA%`.

## Окружение

- Windows 11.
- Windows PowerShell 5.1.
- Python 3.12.10.
- opencode-provider-sync 0.2.0.
- OpenCode 2.2.6.
- Одна модель OpenRouter.
- Восемь управляемых вариантов.
- Reasoning mode: matrix.
- Efforts: low, high.
- Три выбранных провайдера.
- Восемь резервных копий.
- TTL кеша: 6 часов.

## Контрольная сумма конфигурации

SHA-256 до и после испытаний:

`599AF1788B89B9BBDE4D7615A955923DEF8A43F502638D50961EEAB8051C5225`

Конфигурация оставалась валидной и содержала 4555 символов.

## Подтверждённые параметры Windows Task Scheduler

| Параметр | Значение |
|---|---|
| StartWhenAvailable | True |
| WakeToRun | False |
| DisallowStartIfOnBatteries | False |
| StopIfGoingOnBatteries | False |
| MultipleInstances | IgnoreNew |
| ExecutionTimeLimit | PT15M |
| RestartCount | 3 |
| RestartInterval | PT5M |
| LogonType | Interactive |
| RunLevel | Limited |

Регистрация выполнена без прав администратора.

Пути с пробелами и кириллицей работают корректно.

## Принудительный запуск

Дата: 16 декабря 2026 года.

Время: 14:41:08, UTC+03:00.

Результаты:

- LastTaskResult: 0.
- Result: no_changes.
- Exit code: 0.
- Duration: 0.05s.
- Models processed: 1.
- Variants added: 0.
- Variants changed: 0.
- Variants removed: 0.
- Cache: models:cache-fresh=1, endpoints:cache-fresh=1.
- Warnings: 0.
- Errors: 0.
- Размер журнала после первого запуска: 597 байт.

## Проверка dry-run

Команда `update --dry-run --diff` не изменила:

- конфигурацию OpenCode;
- контрольную сумму конфигурации;
- контрольную сумму постоянного журнала.

## Проверка пропущенного запуска

Задание было назначено на 14:46:00.

Компьютер выключен до назначенного времени и включён после него.

Первоначально планировщик показал:

- NumberOfMissedRuns: 1.
- LastRunTime: 14:41:08.

Пропущенное задание автоматически выполнено в 14:57:52.

Задержка относительно назначенного времени: 11 минут 52 секунды.

После выполнения:

- NumberOfMissedRuns: 0.
- LastTaskResult: 0.
- Result: no_changes.
- Exit code: 0.
- Duration: 0.08s.
- Models processed: 1.
- Variants added: 0.
- Variants changed: 0.
- Variants removed: 0.
- Warnings: 0.
- Errors: 0.

Журнал успешно дополнен новой записью от 14:57:53.

Конфигурация осталась валидной, SHA-256 не изменился.

Постоянное расписание восстановлено на 08:00.

Следующий запуск: 17 декабря 2026 года, 08:00.

## Итог

Все 20 проверок итогового ручного smoke test завершились успешно.

Дефект D1, связанный с некорректной кодировкой статуса Windows Task Scheduler, устранён.

Функциональность E1 и E2 подтверждена практическими испытаниями.

Параметры E3, E4 и E5 подтверждены в реальном Windows Task Scheduler.

## Ограничения

Практически **не проверялись**:

- реальное выполнение задания от аккумулятора;
- принудительное завершение по тайм-ауту;
- повторные попытки после реального сбоя;
- ротация журнала при достижении предельного размера;
- аварийное завершение между записью конфигурации и ownership state;
- одновременная ротация журнала несколькими процессами.

Время 50 и 80 мс относится к синхронизации с актуальным кешем, а не к полному запуску процесса или
сетевому запросу.

Воспроизводимые команды без персональных путей:

```powershell
opencode-provider-sync status
opencode-provider-sync install-schedule --dry-run
opencode-provider-sync install-schedule --yes --time 08:00
(Get-ScheduledTask -TaskName OpenCodeProviderSync).Settings
Start-ScheduledTask -TaskName OpenCodeProviderSync
Get-ScheduledTaskInfo -TaskName OpenCodeProviderSync
opencode-provider-sync update --dry-run --diff
$log = Join-Path $env:LOCALAPPDATA "opencode-provider-sync\logs\scheduled-update.log"
Get-Item -LiteralPath $log | Select-Object Length,LastWriteTime
Get-Content -LiteralPath $log -Tail 40
```
