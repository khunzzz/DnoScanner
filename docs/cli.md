# Команды CLI

Общий синтаксис:

```bash
uv run dnoscanner [GLOBAL_OPTIONS] COMMAND [ARGS]
```

Установленный пакет предоставляет ту же команду без префикса: `dnoscanner ...`.

## Глобальные параметры

| Параметр | Назначение |
|---|---|
| `--workspace UUID` | Текущий workspace. Можно задать через `DNOSCANNER_WORKSPACE`. |
| `--engagement UUID` | Текущий engagement. Можно задать через `DNOSCANNER_ENGAGEMENT`. |
| `--json` | JSON-вывод. Ставится до названия команды. Для `run logs` выводит NDJSON. |
| `--log-level LEVEL` | `DEBUG`, `INFO`, `WARNING` или `ERROR` для runtime-логов текущего процесса в stderr. |
| `--version` | Версия пакета. |
| `--help` | Справка по текущей команде. |

Для большинства engagement-команд нужны оба UUID. Исключения: `doctor`, `model doctor`, `workspace create`, `engagement create` требует только workspace, а `evidence verify` работает с локальным архивом.

Полный список опций конкретной команды всегда доступен через `--help`, например:

```bash
uv run dnoscanner replay --help
uv run dnoscanner browser capture --help
```

## Зависимости команд

| Условие | Команды |
|---|---|
| Только локальные файлы | `evidence verify`, `eval compact`, `eval benchmark`, `eval profile`, `eval compare` |
| PostgreSQL | workspace/engagement, import, queries, backup, outbox и остальные команды состояния |
| PostgreSQL + Temporal + worker | `replay`, `run once/auto/pause/resume/abort`, `finding validate/retest --wait`, `tool run --wait`, `action`, `browser capture`, `sandbox run`, `register run`, `freehand run`, `intercept forward`, интерактивный `run watch` |
| Настроенный agent provider | `brief run`, `plan round` с реальным планированием, autonomous режим, `freehand run`, `model doctor --probe` |
| Настроенный browser | `browser capture`, `register run` |
| Настроенный sandbox | `sandbox run`, `tool run`, `freehand run`, sandboxed browser, `extension publish`, `tool install` с sandbox checks |
| Включённый Caido | `caido doctor`, `caido findings export` |

## Обзор всех групп

| Группа | Назначение |
|---|---|
| `workspace`, `engagement` | Создание рабочего контекста, запуск engagement и полный отчёт. |
| `budget`, `plan`, `run` | Лимиты, planning rounds и autonomous execution. |
| `brief`, `threat-model`, `research` | Engagement Brief, threat model и очередь исследований. |
| `har`, `storage-state`, `replay`, `traffic` | Импорт, сессии, повтор и просмотр трафика. |
| `intercept`, `action` | Ручное изменение запросов и approval/deny. |
| `web`, `browser`, `source` | JavaScript, browser evidence и анализ исходного кода. |
| `sandbox`, `freehand` | Изолированные команды и shell-first agent. |
| `tool`, `target-profile` | Workspace tool manifests, immutable lock, generic execution и профиль цели. |
| `finding`, `evidence` | Submission, список, verification/retest, CVSS, экспорт и офлайн-проверка ZIP. |
| `domain-pack`, `bpg` | DomainPack и Business Process Graph. |
| `knowledge` | Источники знаний, документы, поиск и гипотезы. |
| `model`, `caido` | Диагностика модели и Caido integration. |
| `register` | Автоматическая регистрация с mailbox. |
| `worker` | Temporal worker и authenticated management API. |
| `extension` | Публикация проверенного extension manifest. |
| `oob` | Out-of-band interactions и listeners. |
| `retention`, `backup`, `outbox` | Жизненный цикл данных и восстановление после сбоев. |
| `eval` | Compaction, профилирование и сравнение agent modes. |
| `doctor` | Проверка загрузки CLI и базовой конфигурации. |

## Контекст и запуск

```bash
uv run dnoscanner doctor
uv run dnoscanner workspace create NAME
uv run dnoscanner --workspace WORKSPACE_ID engagement create CONFIG.json
uv run dnoscanner engagement start
uv run dnoscanner budget create --requests 120
uv run dnoscanner run watch --once
```

`engagement start` переводит `draft → ready → running`. `run watch --once` выводит один JSON snapshot; без флага открывается Textual dashboard.

## Planning и autonomous execution

```bash
uv run dnoscanner brief run
uv run dnoscanner brief show [--plain]
uv run dnoscanner brief annotate 'Текст от оператора'
uv run dnoscanner threat-model show
uv run dnoscanner research queue
uv run dnoscanner plan round [--shadow] [--force]
uv run dnoscanner run once [--budget BUDGET_ID]
uv run dnoscanner run auto [--budget BUDGET_ID] [--interval 5] [--max-rounds 100]
uv run dnoscanner run pause
uv run dnoscanner run resume
uv run dnoscanner run abort
uv run dnoscanner run logs [--once] [--after CURSOR] [--all]
```

`run logs` печатает читаемый live stream без Textual:

- `PLAN` — режим (deterministic coverage или LLM model), proposed/accepted intents и гипотезы/findings, `Failure: <kind>: <failure_reason>` (HTTP status и redacted ответ провайдера или timeout) и `Tokens: input/output/cache; duration`;
- `ANALYSIS` — завершение с числом abuse cases, research tasks и unknowns, токенами и длительностью; сбой анализа выводится отдельной строкой `ERROR ANALYSIS failed (<kind>)` с причиной;
- `ACTION` / `DONE` / `START` — тип действия (`action_kind`), цель и результат (`requests`, HTTP/шаблоны для browser capture);
- `ERROR` — причина сбоя (`action.failed`, `intent.completed` со `failed`, `action.unknown_outcome` с напоминанием о reconciliation), `WAIT` — ожидающий approval.

По умолчанию скрываются повторяющиеся per-artifact `evidence.captured`; `--all` включает их. `--once` выводит текущие события и завершается. `uv run dnoscanner --json run logs --once` печатает NDJSON (`WatchEvent` JSON на строку, секреты заменены на `[redacted]`). `WAIT` обозначает обязательный approval; action ID для решения показывает `run watch --once`.

Если LLM при `brief run` возвращает HTTP-ошибку, таймаут или невалидную схему, команда больше не падает с общим «empty business summary»: она записывает событие `brief.failed` с причиной и завершается с ошибкой вида `Analyst LLM failed (<kind>): HTTP <status>: <reason>`. Для детальных логов воркера (prepare/dispatch/execute action, token usage, stack traces с redaction) используйте stderr процесса `worker run`:

```bash
DNOSCANNER_TELEMETRY__LOG_FORMAT=json uv run dnoscanner worker run
uv run dnoscanner --log-level DEBUG worker run
```

Autonomous workflow сначала выполняет coverage-first baseline без LLM: capture `/` для origin без templates, затем непокрытые GET/HEAD/OPTIONS и POST только из browser forms. Side-effecting POST по-прежнему требует approval. Когда свободных baseline cells не остаётся, подключается LLM для гипотез и нестандартных действий. Shadow rounds всегда остаются LLM-only и не создают intents.

Autonomous workflow просыпается по domain events через outbox/Temporal signal. Параметр `--interval` задаёт heartbeat fallback. Неизменный state hash и уже доказанные goals не создают LLM-вызовы. Завершённые и активные одинаковые actions не запускаются повторно. `run abort` немедленно уведомляет активные child workflows, включая ожидающие approval. Finding candidates автоматически передаются в verification workflow.

## Трафик и сессии

```bash
uv run dnoscanner har import PATH --role ROLE
uv run dnoscanner storage-state import PATH --origin ORIGIN --role ROLE
uv run dnoscanner replay TEMPLATE_ID --budget BUDGET_ID --role ROLE [--wait]
uv run dnoscanner traffic list [--role ROLE]
uv run dnoscanner traffic show EXCHANGE_ID
uv run dnoscanner traffic follow [--role ROLE] [--once]
uv run dnoscanner traffic annotate EXCHANGE_ID 'Текст'
uv run dnoscanner traffic annotations [--exchange EXCHANGE_ID]
```

Дополнительные replay options: `--mode baseline|proof|verification|negative_control`, `--protocol http1|http2|websocket|sse`, `--noise-profile passive|low|normal|aggressive`, `--idempotency-key KEY`.

## Intercept и approvals

```bash
uv run dnoscanner intercept hold TEMPLATE_ID
uv run dnoscanner intercept modify INTERCEPT_ID [OPTIONS]
uv run dnoscanner intercept forward INTERCEPT_ID --budget BUDGET_ID --role ROLE [--wait]
uv run dnoscanner intercept drop INTERCEPT_ID
uv run dnoscanner action approve ACTION_ID
uv run dnoscanner action deny ACTION_ID
```

`intercept modify` поддерживает `--method`, `--path`, повторяемые `--set-header` и `--drop-header`, `--body`, `--media-type`, `--clear-body`.

## Web, browser и source

```bash
uv run dnoscanner web analyze-js PATH --url SOURCE_URL --role ROLE [--source-map PATH]
uv run dnoscanner browser capture URL --budget BUDGET_ID --role ROLE [--trace] [--wait]
uv run dnoscanner source import DIRECTORY [--role analyst]
uv run dnoscanner source symbols SNAPSHOT_ID [QUERY]
uv run dnoscanner source routes SNAPSHOT_ID [QUERY] [--method METHOD]
uv run dnoscanner source calls SNAPSHOT_ID [QUERY]
uv run dnoscanner source dataflows SNAPSHOT_ID [QUERY]
```

Browser options: `--full-page/--no-full-page`, `--timeout`, `--max-requests`, `--evidence-role`, `--idempotency-key`.

Capture извлекает ссылки и GET/POST-формы, проверяет каждый URL по scope и создаёт request templates с coverage cells для planner. Чувствительные query values сохраняются только как secret references. Тела POST-форм содержат имена полей с пустыми значениями и хранятся как evidence artifacts; шаблоны разных ролей разделены. В событии `browser.captured` поля `templates`, `links`, `forms` и `out_of_scope` показывают результат извлечения.

## Sandbox и FreeHand

```bash
uv run dnoscanner sandbox doctor
uv run dnoscanner sandbox run IMAGE_DIGEST --budget BUDGET_ID [OPTIONS] -- COMMAND [ARGS]
uv run dnoscanner freehand run GOAL --budget BUDGET_ID --image IMAGE_DIGEST --authorized
```

Sandbox options: `--backend docker|gvisor|firecracker`, `--network none|scoped`, `--input-artifact UUID`, `--secret ID:VERSION`, `--timeout`, `--max-network-requests`, `--network-rps`, `--idempotency-key`.

FreeHand дополнительно принимает `--backend docker|gvisor`, `--network none|scoped`, `--runtime`, `--max-command-timeout`.

## Workspace tools и TargetProfile

Минимальный executable manifest расширяет extension manifest полем `execution`:

```json
{
  "api_version": 1,
  "name": "nuclei",
  "version": "1.0.0",
  "capabilities": ["http.scan"],
  "input_schema_json": "{\"type\":\"object\"}",
  "output_schema_json": "{\"type\":\"object\"}",
  "platforms": ["linux"],
  "image_digest": "sha256:IMAGE_DIGEST_HEX",
  "execution": {
    "backend": "gvisor",
    "command": ["nuclei", "-target", "{target}", "-jsonl", "-o", "{output}"],
    "output_parser": "nuclei-jsonl",
    "output_name": "result.jsonl",
    "network": {"mode": "scoped", "max_requests": 100, "requests_per_second": 2}
  }
}
```

Поддерживаемые placeholders: `{target}`, `{output}`, `{input_dir}`, `{output_dir}` и `{input.FIELD}`. Подстановка происходит в argv без shell. Parser names: `none`, `nuclei-jsonl`, `nmap-xml`, `httpx-jsonl`, `ffuf-json`.

```bash
uv run dnoscanner tool install ./nuclei.json
uv run dnoscanner tool list
uv run dnoscanner tool run nuclei --version 1.0.0 \
  --target https://target.example --input '{}' --budget BUDGET_ID --wait

uv run dnoscanner target-profile show
uv run dnoscanner target-profile refresh
```

`tool run` использует current lock или явный `--lock LOCK_ID`. Повторный вызов принимает `--idempotency-key`. Raw output сохраняется как evidence; parser output становится bounded observations. Nuclei records не становятся confirmed findings автоматически.

## Findings и evidence

```bash
uv run dnoscanner finding list
uv run dnoscanner finding show FINDING_ID
uv run dnoscanner finding submit ./finding.json
uv run dnoscanner finding validate FINDING_ID [--target-build BUILD] [--wait]
uv run dnoscanner finding retest FINDING_ID PARENT_RUN_ID --target-build BUILD [--wait]
```

Submission JSON принимает `asset_ids`, `goal_ids`, `root_cause`, `vulnerability_class`, `affected_component`, `title`, `summary`, `remediation`, `demonstrated_impact`, `potential_impact` и `evidence`. Каждый evidence item содержит `evidence_id` и `role`. Если `--target-build` не указан при первой validation, он выводится из evidence; все связанные evidence должны иметь один известный build.

```bash
uv run dnoscanner finding severity FINDING_ID \
  --vector VECTOR --rationale TEXT --business-risk RISK

uv run dnoscanner finding export FINDING_ID \
  [--format json,md,html,zip] [--output DIRECTORY]

uv run dnoscanner evidence verify ARCHIVE.zip

uv run dnoscanner engagement report \
  [--format json,md,html,zip,sarif,har] [--output DIRECTORY]
```

## Knowledge и Business Process Graph

```bash
uv run dnoscanner knowledge sources add SOURCE.yaml
uv run dnoscanner knowledge sources doctor
uv run dnoscanner knowledge import PATH --source SOURCE_ID --title TITLE --url URL
uv run dnoscanner knowledge search QUERY [--source SOURCE_ID] [--namespace public] [--limit 10]
uv run dnoscanner knowledge inspect DOCUMENT_ID
uv run dnoscanner knowledge hypothesize DOCUMENT_ID [REQUIRED_OPTIONS]
uv run dnoscanner domain-pack install PACK.json
uv run dnoscanner bpg show
```

Для `knowledge hypothesize` обязательны statement, минимум один asset, role, risk, action, experiment, success и falsify. Точные имена параметров показывает `uv run dnoscanner knowledge hypothesize --help`.

## Registration, model и Caido

```bash
uv run dnoscanner register run URL --budget BUDGET_ID --role ROLE [--wait]
uv run dnoscanner model doctor [--probe]
uv run dnoscanner caido doctor
uv run dnoscanner caido findings export FINDING_ID --request-id CAIDO_REQUEST_ID
```

## Workers и extensions

```bash
uv run dnoscanner worker run
uv run dnoscanner worker serve [--host 127.0.0.1] [--port 8443] [TLS_OPTIONS]
uv run dnoscanner extension publish MANIFEST.json [--core-version 0.1.0]
```

`worker serve` требует OIDC JWKS URL и issuer. Для mTLS одновременно передаются `--certificate`, `--private-key` и `--certificate-authority`; `--crl` опционален.

## OOB

```bash
uv run dnoscanner oob register --kind dns|http|email [--ttl 300]
uv run dnoscanner oob wait INTERACTION_ID [--timeout 30]
uv run dnoscanner oob serve --kind dns|http|email [--host HOST] [--port PORT] [--domain DOMAIN]
```

Сначала зарегистрируйте interaction и используйте выданный correlation address. Примеры listeners приведены в [runbook](operations.md#oob-listeners).

## Backup, retention и outbox

```bash
uv run dnoscanner backup create --output ARCHIVE.gbbackup --key-output KEY_FILE
uv run dnoscanner backup inspect ARCHIVE.gbbackup
uv run dnoscanner backup verify ARCHIVE.gbbackup --key KEY_FILE
uv run dnoscanner backup restore ARCHIVE.gbbackup --key KEY_FILE
uv run dnoscanner retention apply --rule trace:86400 --rule browser-video:3600
uv run dnoscanner outbox dead [--limit 100]
uv run dnoscanner outbox retry EVENT_ID
```

Restore требует пустой target workspace и совпадение migration checksums и vault key fingerprint. Подробная последовательность — в [runbook](operations.md).

## Evaluation

```bash
uv run dnoscanner eval compact CONTEXT.json [--output COMPACT.json]
uv run dnoscanner eval benchmark CONTEXT.json [--iterations 100] [--output REPORT.json]
uv run dnoscanner eval profile CONTEXT.json [--iterations 100] --output PROFILE.txt
uv run dnoscanner eval compare --freehand FREEHAND.json --planning PLANNING.json
```
