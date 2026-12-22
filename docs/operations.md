# Operational runbook

Документ предназначен операторам развёрнутого DnoScanner. Пользовательские команды описаны в [CLI reference](cli.md), переменные — в [настройках](configuration.md).

## Базовая конфигурация

В production используйте постоянные раздельные пути и private database network:

```bash
export DNOSCANNER_DATABASE__DSN='postgresql://USER:PASSWORD@postgres/dnoscanner'
export DNOSCANNER_ARTIFACT_ROOT='/var/lib/dnoscanner/artifacts'
export DNOSCANNER_VAULT_ROOT='/var/lib/dnoscanner/vault'
export DNOSCANNER_TEMPORAL__ADDRESS='temporal:7233'
```

CLI применяет checksummed PostgreSQL migrations под advisory lock при создании application container. Database, artifacts, vault и backup encryption keys должны иметь раздельные access policies.

## Регулярные проверки

```bash
uv run dnoscanner model doctor
uv run dnoscanner caido doctor
uv run dnoscanner outbox dead --limit 100
```

`caido doctor` нужен только при включённом Caido. Provider probe выполняет внешний запрос:

```bash
uv run dnoscanner model doctor --probe
```

Запускайте probe только для явно включённого провайдера с утверждённой data policy.

## Резервное копирование

Создайте зашифрованный workspace backup и отдельный 32-byte key:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" backup create \
  --output /secure-backups/workspace.gbbackup \
  --key-output /secure-keys/workspace.key
```

Проверьте архив:

```bash
uv run dnoscanner backup inspect /secure-backups/workspace.gbbackup
uv run dnoscanner backup verify /secure-backups/workspace.gbbackup \
  --key /secure-keys/workspace.key
```

Ключ записывается с mode `0600` и не выводится в терминал. Храните его отдельно от архива.

Backup содержит зашифрованное domain state и artifacts, vault references и key fingerprints, extension/config versions и migration checksums. Vault secret envelopes и master key управляются отдельной key-management процедурой.

## Восстановление в чистом окружении

1. Подготовьте пустую PostgreSQL database, пустой artifact directory и остановленные workers.
2. Восстановите исходный vault master key через key-management процедуру в target vault root.
3. Настройте `DNOSCANNER_DATABASE__DSN`, `DNOSCANNER_ARTIFACT_ROOT` и `DNOSCANNER_VAULT_ROOT` на чистое окружение.
4. Проверьте архив до restore:

```bash
uv run dnoscanner backup inspect /secure-backups/workspace.gbbackup
uv run dnoscanner backup verify /secure-backups/workspace.gbbackup \
  --key /secure-keys/workspace.key
```

5. Выполните restore:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" backup restore \
  /secure-backups/workspace.gbbackup \
  --key /secure-keys/workspace.key
```

Restore требует:

- пустой target workspace;
- совпадающие migration checksums;
- совпадающий vault key fingerprint;
- валидные artifacts и поддерживаемую schema version.

Запускайте workers только после успешного restore. Проверьте наличие `backup.restored` в audit events. Temporal workflows продолжаются по существующим workflow IDs и task queues; restore drill проверяет continuation без повторения завершённого side effect.

Если сбой произошёл после записи immutable artifact, но до database commit, устраните причину и повторите restore. Content-addressed orphan payload можно позже обработать retention без изменения domain state.

## Retention

TTL задаётся явно для каждой artifact role:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" --engagement "$ENGAGEMENT_ID" \
  retention apply \
  --rule trace:86400 \
  --rule browser-video:3600
```

Значение после двоеточия — TTL в секундах. Proof, baseline, verification и другие non-context evidence защищены. Shared content сохраняется, пока существует другой reference.

Перед сокращением retention проверьте события `cleanup.planned`, `cleanup.deleted` и `cleanup.failed`.

## OOB listeners

Сначала зарегистрируйте interaction, затем используйте его correlation address в проверке:

```bash
uv run dnoscanner --workspace "$WORKSPACE_ID" --engagement "$ENGAGEMENT_ID" \
  oob register --kind dns
```

Примеры listeners для лаборатории:

```bash
uv run dnoscanner oob serve --kind dns --host 127.0.0.1 --port 5353 --domain oob.example
uv run dnoscanner oob serve --kind email --host 127.0.0.1 --port 2525 --domain oob.example
uv run dnoscanner oob serve --kind http --host 127.0.0.1 --port 8081
```

DNS использует `workspace.interaction.oob.example` как QNAME. SMTP использует `workspace.interaction@oob.example` как recipient.

Оставляйте listeners в private network или за controlled ingress. Payloads сохраняются как sensitive evidence; events содержат correlation и lifecycle metadata.

## Dead-letter в outbox

`worker run` запускает outbox relay вместе с Temporal worker. Relay преобразует значимые observation/finding/verification events в signals autonomous workflow. Отсутствие уже завершённого workflow считается нормальным завершением delivery; временная недоступность Temporal использует retry/dead-letter механизм.

1. Посмотрите события:

```bash
uv run dnoscanner outbox dead --limit 100
```

2. Установите причину сбоя publisher и восстановите credentials/connectivity. Не копируйте payload secrets в tickets или logs.
3. Повторите конкретное событие:

```bash
uv run dnoscanner outbox retry EVENT_ID
```

4. Наблюдайте queue lag и повторные dead letters. При продолжающихся poison events остановите relay и разберите schema/consumer failure.

Expired claim не может быть acknowledged прежним owner. Retried dead letter получает новый claim и проходит обычные idempotency checks.

## Неизвестный результат выполнения

При `unknown_outcome`:

1. Поставьте engagement на pause.
2. Найдите action ID, executor receipt, connection provenance и уже сохранённые evidence.
3. Сверьте фактическое состояние цели: side effect мог произойти даже при client timeout.
4. Зафиксируйте результат reconciliation и только затем решайте, допустим ли новый action.

Не повторяйте side-effecting request только из-за таймаута клиента.

## Диагностика анализа и ошибок LLM

События домена хранятся в PostgreSQL и доступны через `run logs` (`--json` даёт NDJSON). Оперативные runtime-логи пишутся процессами CLI и worker в stderr; для прода используйте `DNOSCANNER_TELEMETRY__LOG_FORMAT=json`, для отладки одного запуска — `--log-level DEBUG`.

```bash
uv run dnoscanner run logs --once
uv run dnoscanner --json run logs --after CURSOR
DNOSCANNER_TELEMETRY__LOG_FORMAT=json uv run dnoscanner worker run
```

Если анализ (`brief run`) не завершается, проверьте `run logs --once` на событие `brief.failed` или stderr запуска: причина больше не скрывается пустым summary.

| Причина в логе | Что проверить |
|---|---|
| `HTTP 401` / `invalid credentials` | API key, `DNOSCANNER_AGENTS__API_KEY` / `API_KEY_FILE`, base URL провайдера. |
| `HTTP 403` | Права ключа на модель и разрешение `ALLOW_TARGET_DATA`. |
| `HTTP 404` | Имя `model` и `base_url` (проверьте `/v1` суффикс). |
| `HTTP 429` | Rate limit или квоту провайдера; снизьте частоту раундов/параллелизм. |
| `5xx` или `unavailable` без HTTP status | Доступность провайдера, сеть/egress proxy, повторяющиеся provider ошибки — пауза autonomous режима. |
| `timeout` / `APITimeoutError` | Таймаут провайдера или сети; проверьте доступность endpoint и нагрузку worker. |
| `schema_invalid` | Модель не укладывается в output schema или предлагает невалидные references/параметры; подробность в `failure_reason` (до 300 символов, redacted). |

При `planner_failure` planning round уходит в `degraded` recovery и не принимает слепых интентов. Верификатор при недоступности LLM сохраняет безопасный `inconclusive` verdict и дописывает причину в `notes` (а также пишет warning в stderr). Секреты и sensitive ключи маскируются в обоих потоках, но не пересылайте raw provider bodies без проверки.

## Инцидент с remote worker

1. Выполните drain через authenticated management API.
2. Остановите enrollment/heartbeat и дождитесь истечения active leases.
3. Восстановите persistence или подключение к ней.
4. Перезапустите workers с прежними workflow IDs и task queue capability assignments.
5. До анализа payloads проверьте cross-workspace denial, expired credentials и revoked principals.

## Security incident

- Отзовите затронутые sessions и vault references.
- Поставьте engagement на pause.
- Отключите затронутый provider или extension.
- Сохраните proof evidence.
- Выполните vault key rotation через key-management процедуру, не помещая ключи в backup/config files.
- Проверьте sensitive artifacts, provider disclosure policy, Caido tokens и OIDC/mTLS audit lineage перед resume.
