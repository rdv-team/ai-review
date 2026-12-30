# Диагностика RDV AIR

## `review-tasks` не находится в PATH

```powershell
python -m pipx ensurepath
```

Откройте новый терминал и проверьте установку:

```powershell
python -m pipx list
python -m pipx environment --value PIPX_BIN_DIR
Get-Command review-tasks
```

До обновления `PATH` entry point можно проверить по точному пути:

```powershell
$reviewTasksBin = python -m pipx environment --value PIPX_BIN_DIR
& (Join-Path $reviewTasksBin "review-tasks.exe") --help
```

После этого добавьте фактический `PIPX_BIN_DIR` в User PATH, если `ensurepath`
его не добавил, и перезапустите IDE/терминал. Проверьте `review-tasks --help`
из будущего workspace и окружения запуска сервиса. Не подменяйте весь PATH.

Если пакета нет в списке pipx, установите его из нужного Release. Если пакет
есть, но entry point отсутствует, выполните `python -m pipx reinstall review-tasks`
и повторите проверку. Ошибка `No module named review_tasks` при системном
`python -m review_tasks` после pipx означает другое окружение Python.
Если работает только `python -m review_tasks`, setup не завершён: требуется
работающий executable `review-tasks`, доступный по PATH. Для выбранного venv
проверьте установку пакета и доступность его Scripts directory в каждом
окружении запуска.

## Local service не видит CLI

Путь к `review-tasks` можно задать явно:

```powershell
$env:REVIEW_TASKS_CLI_BIN = (Get-Command review-tasks).Source
```

Если сервис не видит `review-tasks` или `opencode`, проверьте
`PATH`, итоговые настройки сервиса и пути к agent CLI.

После изменения Windows User/System env перезапустите IDE или терминал,
из которого запускаете сервис, затем сам сервис. Старый родительский процесс
может передать новому сервису старые значения. Внешние токены проверяйте только
как `present` / `missing`, не выводите их значения.

## OpenCode V2 повторно читает материалы ревью после сжатия контекста

Если агент посреди ревью заново читает инструкции и уже изученный код, сравните
соседние события `step_finish` в `opencode.stdout.log` одной сессии. Для оценки
размера входа сложите `part.tokens.input`, `part.tokens.cache.read` и
`part.tokens.cache.write`. В одном из запусков OpenCode 2.4.3 после сжатия
вход сократился со 169 202 до 25 965 токенов.

При [автоматическом сжатии](https://opencode.ai/docs/compaction) OpenCode
заменяет часть истории сводкой. Подготовка сводки может начаться в фоне
раньше, чем сократится вход. Настройка `compatibility.reasoningField`
отвечает за передачу рассуждений между шагами и не задаёт размер окна.

1. Проверьте, какую модель и какой профиль OpenCode V2 использует процесс ревью.
2. Сверьте `limit.context` с `context_length` провайдера. Если для пользовательской
   модели действует стандартное окно 200 000 токенов, а провайдер поддерживает
   больше, [укажите размер контекста в профиле](advanced-usage.md#размер-контекста-opencode-v2).
3. В следующем длинном ревью проверьте, продолжает ли расти вход за прежней
   границей. Отключать автоматическое сжатие для этой проверки не требуется.
