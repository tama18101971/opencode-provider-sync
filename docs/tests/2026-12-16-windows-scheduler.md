# Протокол тестирования Планировщика Windows

> Исторический протокол первичного тестирования (12/13 PASS, выявлен D1). После исправления D1 и
> реализации E1–E5 проведён финальный smoke test (20/20 PASS): см.
> `docs/tests/2026-12-16-windows-scheduler-hardening.md`.

Дата: 2026-12-16. Версия: 0.2.0. Windows 11, PowerShell, OpenCode 2.2.6. Источник: консольные результаты ручного тестирования оператором.

## Исходное состояние

JSONC валиден, 4555 символов, 8 вариантов и 8 управляемых записей, matrix low/high, max_providers=3, max_variants=8. SHA-256: 599AF1788B89B9BBDE4D7615A955923DEF8A43F502638D50961EEAB8051C5225. Создана страховочная копия opencode-20261216-140110-314254.jsonc. Служба Schedule Running, задача отсутствовала.

## Результаты

| Проверка | Результат |
|---|---|
| install-schedule --dry-run, отсутствие регистрации | PASS |
| Регистрация с подтверждением, RunLevel Limited | PASS |
| Пути с пробелами и кириллицей, аргументы CMD | PASS |
| Принудительный запуск 14:06:24 | PASS |
| LastTaskResult=0 | PASS |
| SHA-256 и валидность JSONC | PASS |
| Повторная регистрация, одна задача | PASS |
| uninstall-schedule --dry-run, задача сохранена | PASS |
| Удаление, количество задач 0 | PASS |
| Повторное удаление, exit 0 | PASS |
| Автоматический запуск в 14:13:00, LastTaskResult=0, missed runs=0 | PASS |
| Ownership state по status, 8 записей, время неизменно | PASS |
| Читаемость статуса зарегистрированной задачи | FAIL |

Время локальное. После автоматического запуска SHA-256 исходного JSONC совпала, число резервных копий осталось 8. Файловые журналы не обнаружены. Нулевой код завершения и сохранность конфигурации подтверждены; внутренние этапы обновления независимо не подтверждены.

## Фактические настройки задачи

| Параметр | Значение |
|---|---|
| LogonType | Interactive |
| RunLevel | Limited |
| StartWhenAvailable | False |
| WakeToRun | False |
| DisallowStartIfOnBatteries | True |
| StopIfGoingOnBatteries | True |
| MultipleInstances | IgnoreNew |
| ExecutionTimeLimit | PT72H |
| RestartCount | 0 |
| RestartInterval | отсутствует |

На момент завершения проверки зарегистрирована ежедневная задача на 14:13; следующий запуск 17.12.2026 14:13. Возврат на 08:00 ещё не подтверждён.

## Воспроизведение

```powershell
opencode-provider-sync install-schedule --dry-run
opencode-provider-sync install-schedule
Get-ScheduledTask -TaskName OpenCodeProviderSync
Start-ScheduledTask -TaskName OpenCodeProviderSync
Get-ScheduledTaskInfo -TaskName OpenCodeProviderSync
opencode-provider-sync validate
opencode-provider-sync status
opencode-provider-sync install-schedule
opencode-provider-sync uninstall-schedule --dry-run
opencode-provider-sync uninstall-schedule
opencode-provider-sync uninstall-schedule
$LASTEXITCODE
$testTime = (Get-Date).AddMinutes(3).ToString("HH:mm")
opencode-provider-sync install-schedule --time $testTime
# Дождаться времени запуска без ручного запуска
Get-ScheduledTaskInfo -TaskName OpenCodeProviderSync
(Get-ScheduledTask -TaskName OpenCodeProviderSync).Settings
```

При реальных операциях оператор подтверждал y. SHA-256 проверялась через Get-FileHash до и после запусков.

## Замечания перед релизом

- D1 (P3): статус содержит символы замены вместо кириллицы и первую строку с папкой вместо понятного статуса. Вероятная причина — декодирование вывода schtasks как UTF-8. Предпочтительно формировать статус независимо от локализованного текста.
- E1 (предлагаемый P2): постоянный журнал автоматических обновлений с ротацией и безопасным редактированием секретов.
- E2 (предлагаемый P2): StartWhenAvailable=True для пропущенных запусков. Фактически False; сценарий выключения и последующего входа не тестировался.
- E3 (предлагаемый P3): явно определить политику питания от батареи; предложено разрешить запуск и завершение обновления от батареи.
- Дополнительно рассмотреть разумный предел времени выполнения вместо 72 часов. IgnoreNew и WakeToRun=False сохранить.

## Итог

12/13 функциональных проверок PASS, одна FAIL (локализованный статус). Основные операции планировщика работоспособны в проверенной среде. Политики пропущенного запуска, батареи, сбоя сети, перезагрузки и других ОС не проверены практически. Исходный код не изменялся. Перед окончательным релизом рекомендуется устранить D1, реализовать согласованные улучшения и повторить smoke test.
