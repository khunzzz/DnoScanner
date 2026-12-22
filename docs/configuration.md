# Настройка

DnoScanner читает runtime-настройки из переменных окружения с префиксом `DNOSCANNER_`. Вложенные секции разделяются двумя подчёркиваниями:

```text
DNOSCANNER_DATABASE__DSN
DNOSCANNER_TEMPORAL__ADDRESS
DNOSCANNER_AGENTS__API_KEY
```

Файл `engagement.json` описывает конкретное исследование. Он не заменяет runtime-настройки PostgreSQL, Temporal, vault и провайдеров.

Неизвестные поля вложенных settings и engagement JSON отклоняются благодаря `extra="forbid"`. Это помогает заметить опечатку до выполнения действия.

## Минимальная локальная конфигурация

Для quickstart достаточно значений по умолчанию:

```bash
export DNOSCANNER_DATABASE__DSN='postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner'
export DNOSCANNER_TEMPORAL__ADDRESS='127.0.0.1:7233'
export DNOSCANNER_ARTIFACT_ROOT="$PWD/runs/artifacts"
export DNOSCANNER_VAULT_ROOT="$PWD/runs/vault"
```

PostgreSQL запускается через `docker compose up -d postgres`. Temporal нужен только для active workflows.

## Основные настройки

| Переменная | Значение по умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_DATABASE__DSN` | `postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner` | PostgreSQL DSN; хранится как `SecretStr`. |
| `DNOSCANNER_TEMPORAL__ADDRESS` | `127.0.0.1:7233` | Адрес Temporal frontend. |
| `DNOSCANNER_TEMPORAL__NAMESPACE` | `default` | Temporal namespace. |
| `DNOSCANNER_TEMPORAL__TASK_QUEUE` | `dnoscanner-core` | Общая task queue для core worker. |
| `DNOSCANNER_ARTIFACT_ROOT` | `runs/artifacts` | Content-addressed immutable artifacts. |
| `DNOSCANNER_VAULT_ROOT` | `runs/vault` | Локальный зашифрованный vault и его master key. |
| `DNOSCANNER_HAR_MAX_BYTES` | `20000000` | Максимальный размер HAR; допустимо до 100 MB. |
| `DNOSCANNER_JAVASCRIPT_MAX_BYTES` | `20000000` | Максимальный размер JS или source map; допустимо до 100 MB. |

Artifact root и vault root должны находиться на постоянном хранилище. Потеря `master.key` делает сохранённые secret envelopes нечитаемыми. Ключ не входит в workspace backup и управляется отдельно.

## Agent provider

LLM выключена по умолчанию.

| Переменная | Значение по умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_AGENTS__ENABLED` | `false` | Включает planner, analyst, independent verifier и agent-based режимы. |
| `DNOSCANNER_AGENTS__KIND` | `local` | `local`, `openrouter`, `deepseek`, `glm`, `kimi`, `kimi-subscription`, `glm-subscription`. |
| `DNOSCANNER_AGENTS__MODEL` | пусто | Имя модели; обязательно при включённом провайдере. |
| `DNOSCANNER_AGENTS__API_KEY` | не задан | Ключ удалённого провайдера; хранится как `SecretStr`. |
| `DNOSCANNER_AGENTS__API_KEY_FILE` | не задан | Альтернатива API_KEY: путь к файлу с ключом; содержимое читается только при создании provider client. Нельзя использовать вместе с API_KEY. |
| `DNOSCANNER_AGENTS__BASE_URL` | endpoint выбранного provider | OpenAI-compatible base URL. Произвольный URL разрешён для local и официальных subscription endpoints. |
| `DNOSCANNER_AGENTS__ALLOW_TARGET_DATA` | `false` | Явное разрешение передавать target data удалённому провайдеру. |

### Локальный провайдер

```bash
export DNOSCANNER_AGENTS__ENABLED=true
export DNOSCANNER_AGENTS__KIND=local
export DNOSCANNER_AGENTS__MODEL='LOCAL_MODEL_NAME'
export DNOSCANNER_AGENTS__BASE_URL='http://127.0.0.1:11434/v1'
uv run dnoscanner model doctor
uv run dnoscanner model doctor --probe
```

API key для local не обязателен. `--probe` выполняет реальный provider request.

### Удалённый провайдер

```bash
export DNOSCANNER_AGENTS__ENABLED=true
export DNOSCANNER_AGENTS__KIND=openrouter
export DNOSCANNER_AGENTS__MODEL='PROVIDER_MODEL_NAME'
export DNOSCANNER_AGENTS__API_KEY='SECRET_API_KEY'
export DNOSCANNER_AGENTS__ALLOW_TARGET_DATA=true
uv run dnoscanner model doctor
```

Перед включением `ALLOW_TARGET_DATA` утвердите provider data policy: какие target names, URLs, ответы и evidence могут покидать контур. `model doctor` маскирует ключ и выводит только признак его наличия.

Вместо environment variable с ключом можно использовать файл:

```bash
chmod 600 /secure/path/provider.key
export DNOSCANNER_AGENTS__API_KEY_FILE=/secure/path/provider.key
```

Файл должен содержать только ключ. Путь может использоваться всеми agent roles и сохраняется в environment worker без добавления самого ключа в Temporal history.

Предустановленные endpoints:

| Kind | Base URL |
|---|---|
| `local` | `http://127.0.0.1:11434/v1` |
| `openrouter` | `https://openrouter.ai/api/v1` |
| `deepseek` | `https://api.deepseek.com/v1` |
| `glm` | `https://open.bigmodel.cn/api/paas/v4` |
| `kimi` | `https://api.moonshot.cn/v1` |
| `kimi-subscription` | `https://api.kimi.com/coding/v1` |
| `glm-subscription` | `https://open.bigmodel.cn/api/coding/paas/v4` |

## Telemetry

Метрики OpenTelemetry включаются при указании OTLP/HTTP endpoint:

```bash
export DNOSCANNER_TELEMETRY__METRICS_ENDPOINT='http://127.0.0.1:4318'
export DNOSCANNER_TELEMETRY__SERVICE_NAME='dnoscanner'
export DNOSCANNER_TELEMETRY__EXPORT_INTERVAL_MS=10000
export DNOSCANNER_TELEMETRY__LOG_LEVEL='INFO'
export DNOSCANNER_TELEMETRY__LOG_FORMAT='json'
```

| Переменная | По умолчанию | Ограничение |
|---|---|---|
| `DNOSCANNER_TELEMETRY__METRICS_ENDPOINT` | не задан | Без него SDK metrics не экспортируются. |
| `DNOSCANNER_TELEMETRY__SERVICE_NAME` | `dnoscanner` | Имя сервиса в telemetry и поле `service` в JSON-логах. |
| `DNOSCANNER_TELEMETRY__EXPORT_INTERVAL_MS` | `10000` | От 100 до 300000 ms. |
| `DNOSCANNER_TELEMETRY__LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` или `CRITICAL` (регистр не важен). |
| `DNOSCANNER_TELEMETRY__LOG_FORMAT` | `console` | `console` для терминала или `json` (NDJSON по одной записи на строку) для log collectors. |

Runtime logs пишутся **в stderr** и не попадают в stdout, поэтому машинный JSON stdout (`--json`) не смешивается с логами. Логирование включается при старте CLI (включая `worker run` и `worker serve`). Формат `console` печатает строки `timestamp LEVEL logger message key=value ...`; формат `json` — объекты с `timestamp`, `level`, `logger`, `service`, `message`, correlation-полями и структурными extras (`action_kind`, `outcome`, `duration_ms`, `failure_reason` и др.).

В planning, analyst и Temporal activities контекст (`correlation_id`, `engagement_id`, `action_id`) привязывается автоматически через context variables. Сообщения, extras и stack trace проходят redaction: маскируются `token=...`, `password=...`, `Bearer ...` и поля со значениями `authorization`, `cookie`, `credential`, `secret`, `api_key` и т.п. При уровне выше `DEBUG` внутренние INFO-логи `httpx`, `httpcore`, `openai` и `temporalio` приглушаются до `WARNING`. Глобальный флаг CLI `--log-level` временно переопределяет `log_level` для одного запуска.

Raw HTTP/DB payload auto-instrumentation не включается этой настройкой. Для оценки стоимости autonomous режима экспортируются фактические input/output tokens, provider cache reads/writes и число planning rounds, пропущенных без LLM (`dnoscanner.planning.skipped_llm_calls`).

## Browser

Browser выключен по умолчанию.

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_BROWSER__ENABLED` | `false` | Включает browser service. |
| `DNOSCANNER_BROWSER__MODE` | `sandbox` | `sandbox` или `host`. |
| `DNOSCANNER_BROWSER__BACKEND` | `gvisor` | `docker`, `gvisor` или `firecracker`. |
| `DNOSCANNER_BROWSER__IMAGE_DIGEST` | пусто | Обязателен для sandbox mode. |

### Sandbox mode

Соберите pinned image из репозитория:

```bash
BROWSER_IMAGE="$(docker build --quiet \
  --file deploy/browser/Dockerfile \
  deploy/browser)"

export DNOSCANNER_BROWSER__ENABLED=true
export DNOSCANNER_BROWSER__MODE=sandbox
export DNOSCANNER_BROWSER__BACKEND=docker
export DNOSCANNER_BROWSER__IMAGE_DIGEST="$BROWSER_IMAGE"
uv run dnoscanner sandbox doctor
```

Для gVisor должен быть доступен `runsc`; для Firecracker требуется подготовленный host и полный набор путей и hashes.

### Host mode для разработки

```bash
uv run playwright install chromium
export DNOSCANNER_BROWSER__ENABLED=true
export DNOSCANNER_BROWSER__MODE=host
```

Host mode запускает Playwright непосредственно в текущем окружении. Для production используйте sandbox profile. Registration flow также требует host/dev browser в текущей реализации.

## Mailbox

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_MAILBOX__ENABLED` | `false` | Включает mailbox provider. |
| `DNOSCANNER_MAILBOX__KIND` | `mailpit` | `mailpit` или `imap`. |
| `DNOSCANNER_MAILBOX__ENDPOINT` | `http://127.0.0.1:8025` | Mailpit HTTP endpoint или IMAP host. |
| `DNOSCANNER_MAILBOX__USERNAME` | пусто | IMAP username. |
| `DNOSCANNER_MAILBOX__PASSWORD` | не задан | IMAP password; обязателен для IMAP. |
| `DNOSCANNER_MAILBOX__EMAIL_DOMAIN` | `test.local` | Domain для synthetic identities. |

Mailpit для локальной лаборатории:

```bash
export DNOSCANNER_MAILBOX__ENABLED=true
export DNOSCANNER_MAILBOX__KIND=mailpit
export DNOSCANNER_MAILBOX__ENDPOINT='http://127.0.0.1:8025'
export DNOSCANNER_MAILBOX__EMAIL_DOMAIN='test.local'
```

IMAP:

```bash
export DNOSCANNER_MAILBOX__ENABLED=true
export DNOSCANNER_MAILBOX__KIND=imap
export DNOSCANNER_MAILBOX__ENDPOINT='imap.example.com'
export DNOSCANNER_MAILBOX__USERNAME='testing@example.com'
export DNOSCANNER_MAILBOX__PASSWORD='SECRET_PASSWORD'
```

## Caido

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_CAIDO__ENABLED` | `false` | Включает integration и proxy transport. |
| `DNOSCANNER_CAIDO__ENDPOINT` | `http://127.0.0.1:8080` | Caido GraphQL endpoint. |
| `DNOSCANNER_CAIDO__PROXY_URL` | `http://127.0.0.1:8080` | HTTP proxy для replay. |
| `DNOSCANNER_CAIDO__TOKEN` | не задан | Personal access token. |
| `DNOSCANNER_CAIDO__TIMEOUT_SECONDS` | `5.0` | Больше 0 и до 60 секунд. |
| `DNOSCANNER_CAIDO__VERIFY_TLS` | `true` | Проверка TLS certificate. |

```bash
export DNOSCANNER_CAIDO__ENABLED=true
export DNOSCANNER_CAIDO__ENDPOINT='http://127.0.0.1:8080'
export DNOSCANNER_CAIDO__PROXY_URL='http://127.0.0.1:8080'
export DNOSCANNER_CAIDO__TOKEN='CAIDO_PAT'
uv run dnoscanner caido doctor
```

В traffic provenance сохраняется proxy chain и фактический connected endpoint. В Caido экспортируются только confirmed findings, без raw evidence.

## OIDC и удалённый management API

```bash
export DNOSCANNER_OIDC__JWKS_URL='https://identity.example/.well-known/jwks.json'
export DNOSCANNER_OIDC__ISSUER='https://identity.example/'
export DNOSCANNER_OIDC__AUDIENCE='dnoscanner'
```

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `DNOSCANNER_OIDC__JWKS_URL` | пусто | JWKS endpoint; обязателен для `worker serve`. |
| `DNOSCANNER_OIDC__ISSUER` | пусто | Ожидаемый issuer; обязателен для `worker serve`. |
| `DNOSCANNER_OIDC__AUDIENCE` | `dnoscanner` | Ожидаемый audience. |

Запуск API:

```bash
uv run dnoscanner worker serve \
  --host 127.0.0.1 \
  --port 8443 \
  --certificate ./server.crt \
  --private-key ./server.key \
  --certificate-authority ./clients-ca.crt \
  --crl ./revocations.crl
```

Все три основные mTLS-опции передаются вместе. API реализует workspace grants и роли viewer/operator/worker/admin.

## Sandbox и Firecracker

`DNOSCANNER_SANDBOX_PROXY_IMAGE` задаёт pinned image отдельного scoped egress proxy.

Firecracker требует одновременно все шесть значений:

```bash
export DNOSCANNER_FIRECRACKER_EXECUTABLE='/opt/dnoscanner/firecracker'
export DNOSCANNER_FIRECRACKER_EXECUTABLE_SHA256='SHA256_HEX'
export DNOSCANNER_FIRECRACKER_KERNEL='/opt/dnoscanner/vmlinux'
export DNOSCANNER_FIRECRACKER_KERNEL_SHA256='SHA256_HEX'
export DNOSCANNER_FIRECRACKER_ROOTFS='/opt/dnoscanner/rootfs.ext4'
export DNOSCANNER_FIRECRACKER_ROOTFS_SHA256='SHA256_HEX'
export DNOSCANNER_FIRECRACKER_IMAGE_DIGEST='python:3.12-bookworm@sha256:IMAGE_DIGEST'
```

Неполная конфигурация отклоняется. SHA-256 задаётся шестнадцатеричной строкой из 64 символов.

## Конфигурация engagement

Минимальный файл:

```json
{
  "engagement": "local-lab",
  "authorization_confirmed": true,
  "web_targets": ["http://127.0.0.1:8080"],
  "tcp_targets": ["127.0.0.1:443"],
  "allowed_cidrs": ["127.0.0.0/8"]
}
```

Хотя бы один web или TCP target обязателен. Одинаковые targets после нормализации удаляются.

### Верхнеуровневые поля

| Поле | Тип / значение по умолчанию | Правила |
|---|---|---|
| `engagement` | string | Буквы, цифры и символы `.`, `_`, `-`. |
| `authorization_confirmed` | boolean, обязательное | Должно быть `true` при загрузке через CLI. |
| `web_targets` | `[]` | HTTP(S) origins без credentials, path, query и fragment. |
| `tcp_targets` | `[]` | `host:port`, без credentials и path. |
| `allowed_cidrs` | `[]` | IPv4/IPv6 networks; нормализуются с `strict=false`. Пустой список означает отсутствие CIDR-ограничения на уровне этого поля. |
| `output_dir` | `runs` | Относительный путь разрешается относительно каталога config. Runtime artifacts задаются отдельно через `DNOSCANNER_ARTIFACT_ROOT`. |
| `limits` | объект с defaults | Проверяемые ограничения конфигурационного профиля. Для выполнения actions отдельно создаётся budget. |
| `llm` | disabled | Ранний конфигурационный профиль LLM. Для текущего agent runtime используйте `DNOSCANNER_AGENTS__*`. |

### Поля `limits`

| Поле | По умолчанию | Диапазон |
|---|---:|---:|
| `max_requests` | 120 | 1–100000 |
| `max_tasks` | 250 | 1–100000 |
| `max_runtime_seconds` | 180 | 1–100000 |
| `request_timeout_seconds` | 5.0 | 0.1–120 |
| `requests_per_second` | 2.0 | 0.1–120 |
| `max_response_bytes` | 262144 | 1024–5000000 |
| `evidence_body_chars` | 2000 | 0–10000 |
| `max_pages_per_origin` | 20 | 1–100000 |
| `max_retries` | 1 | 1–100000 |
| `error_threshold` | 4 | 1–100000 |

Можно указать только нужные поля: остальные получат значения по умолчанию.

## Где хранятся данные

| Данные | Место |
|---|---|
| Workspaces, engagements, actions, events, findings, metadata | PostgreSQL |
| Durable execution, timers, signals и workflow state | Temporal |
| Raw/redacted evidence и большие payloads | Artifact root |
| Secrets и версии secret references | Vault root |
| CLI context | `DNOSCANNER_WORKSPACE`, `DNOSCANNER_ENGAGEMENT` или глобальные options |

Secrets не должны попадать в events, Temporal payloads, logs, search indexes и model context. В этих местах используются references или redacted metadata. Для восстановления нужны согласованные PostgreSQL, artifact root и vault root; порядок приведён в [runbook](operations.md).
