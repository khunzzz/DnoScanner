# Первый запуск

Этот сценарий помогает установить DnoScanner, создать изолированный engagement, импортировать один HAR-запрос и повторить его через Temporal. В качестве цели используется `http://127.0.0.1:8080`. Подставьте адрес собственной лаборатории, если локальный сервер слушает другой порт.

До шага 6 DnoScanner не отправляет запросы в цель. Сначала создаются состояние, бюджет, evidence и шаблон запроса.

## 1. Подготовьте окружение

Нужны:

- Python 3.12;
- [uv](https://docs.astral.sh/uv/getting-started/installation/) для установки зависимостей из lockfile;
- Docker с Compose для PostgreSQL;
- Temporal CLI для шага 6;
- разрешение на тестирование выбранной цели.

Из корня репозитория выполните:

```bash
uv sync --locked
docker compose up -d postgres
docker compose ps postgres
uv run dnoscanner doctor
```

PostgreSQL доступен только на `127.0.0.1:55433`. DnoScanner использует этот адрес по умолчанию и сам применяет миграции при создании application container.

Если PostgreSQL уже запущен на другом адресе, задайте DSN:

```bash
export DNOSCANNER_DATABASE__DSN='postgresql://USER:PASSWORD@HOST:5432/DATABASE'
```

Для учебного сценария артефакты и vault по умолчанию появятся в `runs/artifacts` и `runs/vault`.

## 2. Создайте конфигурацию engagement

Сохраните файл `engagement.json`:

```json
{
  "engagement": "local-lab",
  "authorization_confirmed": true,
  "web_targets": ["http://127.0.0.1:8080"],
  "tcp_targets": [],
  "allowed_cidrs": ["127.0.0.0/8"]
}
```

Что здесь важно:

- `web_targets` содержит только scheme, host и необязательный port. Путь указывается в HAR или шаблоне, а не в origin.
- `allowed_cidrs` ограничивает фактические IP-адреса подключения. Для локальной лаборатории разрешена только loopback-сеть.
- `authorization_confirmed: true` подтверждает, что оператор имеет право проводить проверку.
- Расход активных действий ограничивается Budget Ledger, который мы создадим следующим шагом.

Полная схема и значения по умолчанию приведены в [справочнике настроек](configuration.md#конфигурация-engagement).

## 3. Создайте рабочий контекст

Workspace объединяет данные клиента или команды. Engagement хранит конкретный scope, роли, evidence и findings.

```bash
WORKSPACE_ID="$(uv run dnoscanner workspace create local-lab)"
ENGAGEMENT_ID="$(uv run dnoscanner \
  --workspace "$WORKSPACE_ID" \
  engagement create ./engagement.json)"

export DNOSCANNER_WORKSPACE="$WORKSPACE_ID"
export DNOSCANNER_ENGAGEMENT="$ENGAGEMENT_ID"
```

Проверьте, что переменные содержат UUID:

```bash
printf 'workspace=%s\nengagement=%s\n' \
  "$DNOSCANNER_WORKSPACE" \
  "$DNOSCANNER_ENGAGEMENT"
```

Переведите engagement в `running` и создайте лимит на 20 запросов:

```bash
uv run dnoscanner engagement start
BUDGET_ID="$(uv run dnoscanner budget create --requests 20)"
printf 'budget=%s\n' "$BUDGET_ID"
```

## 4. Импортируйте HAR

Можно экспортировать HAR из браузера. Для повторяемого примера создайте `traffic.har`:

```json
{
  "log": {
    "version": "1.2",
    "creator": {"name": "getting-started", "version": "1"},
    "entries": [
      {
        "startedDateTime": "2026-01-01T11:59:00Z",
        "time": 5,
        "request": {
          "method": "GET",
          "url": "http://127.0.0.1:8080/account",
          "headers": [
            {"name": "Authorization", "value": "Bearer local-lab-token"}
          ],
          "queryString": [],
          "cookies": []
        },
        "response": {
          "status": 200,
          "statusText": "OK",
          "headers": [],
          "cookies": [],
          "content": {
            "mimeType": "application/json",
            "text": "{\"id\": 1}"
          },
          "redirectURL": ""
        }
      }
    ]
  }
}
```

Здесь используется вымышленный токен. При импорте настоящего HAR секреты переносятся в зашифрованный vault, а в redacted evidence остаётся очищенное представление.

Включите JSON-вывод и сохраните ID первого request template:

```bash
TEMPLATE_ID="$(uv run dnoscanner --json har import ./traffic.har --role user_a \
  | uv run python -c 'import json, sys; print(json.load(sys.stdin)["receipt"]["request_template_ids"][0])')"

printf 'template=%s\n' "$TEMPLATE_ID"
```

Если запросов в scope несколько, удобнее сначала посмотреть весь результат:

```bash
uv run dnoscanner --json har import ./traffic.har --role user_a
```

Повторный импорт того же файла возвращает существующую квитанцию с `duplicate: true`. Записи вне scope не превращаются в replay templates.

## 5. Посмотрите текущее состояние

```bash
uv run dnoscanner run watch --once
```

В JSON-снимке будут:

- состояние `running`;
- созданный бюджет;
- события `engagement.*`, `evidence.captured`, `observation.recorded`, `session.created` и `har.imported`;
- покрытие с ещё не закрытой ячейкой;
- пустой список активных intents.

`run watch --once` только читает PostgreSQL. Интерактивный Textual dashboard без `--once` дополнительно подключается к Temporal для pause/resume/abort.

## 6. Повторите запрос через Temporal

Установите [Temporal CLI](https://docs.temporal.io/cli). В первом отдельном терминале запустите dev server:

```bash
mkdir -p .tmp
temporal server start-dev --db-filename .tmp/temporal.db
```

Во втором терминале, из корня репозитория и с теми же переменными окружения, запустите worker:

```bash
export DNOSCANNER_WORKSPACE='WORKSPACE_UUID'
export DNOSCANNER_ENGAGEMENT='ENGAGEMENT_UUID'
uv run dnoscanner worker run
```

В третьем терминале запустите локальную цель на `127.0.0.1:8080`, затем выполните:

```bash
uv run dnoscanner replay "$TEMPLATE_ID" \
  --budget "$BUDGET_ID" \
  --role user_a \
  --mode baseline \
  --noise-profile low \
  --wait
```

`--wait` дожидается результата workflow. Без него команда возвращает `workflow_id` и `action_id`, а выполнение продолжается в worker.

После replay посмотрите трафик и состояние:

```bash
uv run dnoscanner traffic list
uv run dnoscanner run watch --once
```

ID exchange из `traffic list` позволяет получить подробности:

```bash
uv run dnoscanner traffic show EXCHANGE_ID
```

Старый ответ из HAR остаётся исходным evidence. Вывод о текущем состоянии цели делается по новому exchange.

## 7. Что попробовать дальше

- Импортировать browser storage state и сравнить роли: [практическое руководство](guide.md#har-сессии-и-replay).
- Настроить LLM и сделать shadow planning round: [модели и planning](guide.md#autonomous-режим).
- Включить browser или проверить sandbox: [настройка](configuration.md#browser).
- Экспортировать finding и проверить evidence ZIP: [findings и отчёты](guide.md#findings-и-отчёты).

## Остановка

Остановите worker и Temporal сочетанием `Ctrl+C` в их терминалах. PostgreSQL останавливается командой:

```bash
docker compose down
```

Named volume `postgres-data` при этом сохраняется.

## Если что-то пошло не так

### `Connection refused` на порту 55433

Проверьте `docker compose ps postgres`. Дождитесь статуса `healthy` и убедитесь, что `DNOSCANNER_DATABASE__DSN` указывает на нужную базу.

### `Both --workspace and --engagement are required`

Экспортируйте оба UUID или передайте `--workspace` и `--engagement` до названия команды:

```bash
uv run dnoscanner --workspace WORKSPACE_UUID --engagement ENGAGEMENT_UUID run watch --once
```

### `Provider probe requires an enabled agent provider`

Это ожидаемо при выключенной LLM. Для базового сценария провайдер не нужен. Настройка описана в разделе [Agent provider](configuration.md#agent-provider).

### `Sandboxed browser requires a pinned image digest`

При `DNOSCANNER_BROWSER__MODE=sandbox` нужен digest собранного browser image. Для локальной разработки доступен явно включаемый host mode; оба варианта описаны в разделе [Browser](configuration.md#browser).

### Replay не завершается

Проверьте, что Temporal dev server и `worker run` запущены с одинаковыми `DNOSCANNER_TEMPORAL__ADDRESS`, namespace и task queue. Затем проверьте доступность цели и события через `run watch --once`. При `unknown_outcome` следуйте [runbook](operations.md#неизвестный-результат-выполнения), а не повторяйте side-effecting запрос вслепую.
