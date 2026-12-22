# Практическое руководство

Здесь собраны рабочие сценарии после [первого запуска](getting-started.md). Предполагается, что PostgreSQL запущен, а контекст уже выбран:

```bash
export DNOSCANNER_WORKSPACE='WORKSPACE_UUID'
export DNOSCANNER_ENGAGEMENT='ENGAGEMENT_UUID'
export BUDGET_ID='BUDGET_UUID'
```

Если переменные не заданы, передавайте `--workspace` и `--engagement` до названия команды. Активные действия дополнительно требуют Temporal и `uv run dnoscanner worker run`.

## Основные понятия

- **Workspace** — изолированный набор данных клиента или команды.
- **Engagement** — одно исследование со scope, целями, ролями, событиями и findings.
- **Scope** — точный список HTTP origins, TCP targets и разрешённых IP-сетей. Проверяется при принятии и перед выполнением action.
- **Budget** — отдельный лимит запросов, действий, side effects, токенов и стоимости. CLI создаёт request limit; остальные значения доступны в доменной модели.
- **Action** — намерение выполнить конкретную операцию. До фактического выполнения проходит policy, budget и execution ledger.
- **Observation** — зафиксированный результат действия или импорта.
- **Evidence** — неизменяемый артефакт с SHA-256, источником, ролью и привязкой к engagement.
- **Finding** — утверждение о дефекте с отдельными lifecycle, verification и handling статусами.

LLM может предложить гипотезу или finding candidate. Статус `confirmed` требует проверяемых evidence и прохождения verification flow.

## HAR, сессии и replay

### Импорт трафика

```bash
uv run dnoscanner har import ./traffic.har --role user_a
```

Для автоматизации включите JSON до команды:

```bash
uv run dnoscanner --json har import ./traffic.har --role user_a
```

В `receipt.request_template_ids` находятся ID шаблонов для `replay` и `intercept`. Повторный импорт идемпотентен. Секреты из headers, cookies, query и body сохраняются как vault references; redacted evidence используется для безопасного просмотра.

### Импорт browser storage state

```bash
uv run dnoscanner storage-state import ./state.json \
  --origin http://127.0.0.1:8080 \
  --role user_a
```

Файл должен соответствовать Playwright storage state. Origin должен входить в scope. Сессии разных ролей не смешиваются.

### Повтор запроса

```bash
uv run dnoscanner replay TEMPLATE_ID \
  --budget "$BUDGET_ID" \
  --role user_a \
  --mode baseline \
  --noise-profile low \
  --protocol http1 \
  --wait
```

Доступные режимы:

- `baseline` — исходное поведение;
- `proof` — проверка гипотезы;
- `verification` — независимое подтверждение;
- `negative_control` — контроль, при котором ожидаемый эффект должен отсутствовать.

Протоколы: `http1`, `http2`, `websocket`, `sse`. Для повторяемого automation можно передать стабильный `--idempotency-key`.

Noise profiles ограничивают скорость и параллелизм: `passive`, `low`, `normal`, `aggressive`. Последний требует approval. Точные предустановки находятся в `dnoscanner/domain/noise.py`.

### Просмотр трафика

```bash
uv run dnoscanner traffic list --role user_a
uv run dnoscanner traffic show EXCHANGE_ID
uv run dnoscanner traffic follow --role user_a
uv run dnoscanner traffic follow --once
```

Добавление и чтение аннотаций:

```bash
uv run dnoscanner traffic annotate EXCHANGE_ID 'Проверить с ролью user_b'
uv run dnoscanner traffic annotations --exchange EXCHANGE_ID
```

## Ручное изменение запроса

Intercept создаёт изменяемую копию шаблона. Исходный HAR и исходный template остаются неизменными.

```bash
uv run dnoscanner intercept hold TEMPLATE_ID
```

Команда возвращает `intercept_id`. Измените method, path, headers или body:

```bash
uv run dnoscanner intercept modify INTERCEPT_ID \
  --set-header 'X-Test-Role:user_b' \
  --drop-header 'X-Debug'
```

Тело можно загрузить из файла:

```bash
uv run dnoscanner intercept modify INTERCEPT_ID \
  --body ./request.json \
  --media-type application/json
```

Отправка или отмена:

```bash
uv run dnoscanner intercept forward INTERCEPT_ID \
  --budget "$BUDGET_ID" \
  --role user_b \
  --mode negative_control \
  --requires-approval \
  --wait

uv run dnoscanner intercept drop INTERCEPT_ID
```

При `--requires-approval` workflow ждёт решения оператора:

```bash
uv run dnoscanner action approve ACTION_ID
uv run dnoscanner action deny ACTION_ID
```

Timeout approval не разрешает действие. После resume повторно проверяются action hash и scope.

## JavaScript и source maps

Анализ локального файла не требует Temporal или LLM:

```bash
uv run dnoscanner web analyze-js ./app.js \
  --url http://127.0.0.1:8080/static/app.js \
  --role anonymous \
  --source-map ./app.js.map
```

Анализатор использует Tree-sitter, извлекает routes и HTTP/GraphQL operations, восстанавливает `sourcesContent`, сохраняет raw/redacted evidence и создаёт replay templates только для in-scope origins. Найденные статические secrets остаются candidates: само присутствие строки не доказывает работающую уязвимость.

## Autonomous режим

### 1. Настройте провайдера

Пример локального OpenAI-compatible endpoint:

```bash
export DNOSCANNER_AGENTS__ENABLED=true
export DNOSCANNER_AGENTS__KIND=local
export DNOSCANNER_AGENTS__MODEL='LOCAL_MODEL_NAME'
uv run dnoscanner model doctor
```

Удалённый провайдер требует API key и явного разрешения передавать target data. Варианты и переменные перечислены в [настройках](configuration.md#agent-provider).

`model doctor` только показывает конфигурацию. Реальный запрос выполняется с `--probe`:

```bash
uv run dnoscanner model doctor --probe
```

### 2. Соберите Engagement Brief

```bash
uv run dnoscanner brief run
uv run dnoscanner brief show
uv run dnoscanner brief show --plain  # человекочитаемый анализ, research queue и blockers
uv run dnoscanner threat-model show
uv run dnoscanner research queue
```

Brief содержит бизнес-контекст, abuse cases, unknowns и очередь исследований. Замечание оператора добавляется так:

```bash
uv run dnoscanner brief annotate 'Критичен coupon/refund workflow'
```

### 3. Проверьте planning без изменения состояния

```bash
uv run dnoscanner plan round --shadow
```

Shadow round записывает telemetry-событие, но не создаёт hypotheses и intents. Обычный round:

```bash
uv run dnoscanner plan round
uv run dnoscanner plan round --force
```

Повторный planning при неизменном state hash пропускается; `--force` явно меняет это поведение.

### 4. Запустите выполнение

Один planning round и связанные intents:

```bash
uv run dnoscanner run once --budget "$BUDGET_ID"
```

Durable autonomous workflow:

```bash
uv run dnoscanner run auto \
  --budget "$BUDGET_ID" \
  --interval 5 \
  --max-rounds 100
```

Наблюдение и управление:

```bash
uv run dnoscanner run watch
uv run dnoscanner run watch --once
uv run dnoscanner run pause
uv run dnoscanner run resume
uv run dnoscanner run abort
```

В Textual dashboard клавиши `p`, `r`, `x` означают pause, resume и abort; `q` закрывает экран.

Для обычных живых логов без dashboard:

```bash
uv run dnoscanner run logs
```

Команда показывает planning decisions (mode/model, предложенные и принятые действия, причину сбоя LLM с HTTP-статусом, токены и длительность), результаты `brief run` (`ANALYSIS completed` или `ERROR ANALYSIS failed` с причиной), тип действия и его цель, execution statuses и причины ошибок. Используй `run logs --once` для разового вывода, `--after CURSOR` для продолжения и `--all` для per-artifact evidence events. Глобальный флаг `--json` перед командой (`uv run dnoscanner --json run logs`) переключает вывод на NDJSON. Строка `WAIT` означает обязательный approval; action ID и execution ID для проверки находятся в `run watch --once`. Структурные runtime-логи воркера (prepare/dispatch/execute и LLM-вызовы) пишутся в stderr процесса `worker run` и настраиваются через `DNOSCANNER_TELEMETRY__LOG_FORMAT` и `DNOSCANNER_TELEMETRY__LOG_LEVEL`.

До вызова модели coverage-first planner выполняет базовый обход без LLM: capture `/`, если у origin нет templates, затем unexplored GET/HEAD/OPTIONS. POST выбирается детерминированно только для пустых browser-form templates и требует approval; POST из HAR в baseline автоматически не запускается. LLM подключается после исчерпания baseline cells для гипотез и других исследований.

Planner видит каталог доступных actions и реальные request template IDs. Неизменное состояние пропускает LLM-вызов. Одинаковые action fingerprint и assets дедуплицируются включая completed/failed/cancelled attempts: autonomous режим не повторяет старый capture или expired approval вслепую. Для осознанного повтора используйте отдельную CLI-команда replay/capture. После observations autonomous workflow просыпается через domain event; `--interval` остаётся heartbeat fallback.

Finding candidates, предложенные planner, автоматически проходят детерминированную validation и настроенный verifier. Подтверждение записывает goal proofs и позволяет завершить engagement без отдельного LLM-запроса. Raw sensitive evidence не отправляется verifier: используются redacted версии и ограниченные текстовые slices.

### FreeHand

FreeHand даёт LLM shell-first режим в sandbox с фиксированным image, бюджетом и явным подтверждением полномочий:

```bash
uv run dnoscanner freehand run 'Исследовать coupon/refund workflow' \
  --budget "$BUDGET_ID" \
  --image 'python:3.12-bookworm@sha256:IMAGE_DIGEST' \
  --backend gvisor \
  --network scoped \
  --runtime 1800 \
  --authorized
```

Для сравнения двух сохранённых JSON-результатов:

```bash
uv run dnoscanner eval compare \
  --freehand ./freehand.json \
  --planning ./planning.json
```

## Browser capture

Browser по умолчанию выключен. Сначала настройте [sandbox или host mode](configuration.md#browser), затем выполните:

```bash
uv run dnoscanner browser capture http://127.0.0.1:8080/account \
  --budget "$BUDGET_ID" \
  --role user_a \
  --full-page \
  --trace \
  --timeout 30 \
  --max-requests 50 \
  --wait
```

Сохраняются DOM, скриншот, console/page errors, metadata и опциональный Playwright trace. Scoped route guard проверяет подресурсы и redirects. Для production предусмотрен sandbox profile с pinned image; host mode предназначен для разработки.

Ссылки и GET/POST-формы автоматически превращаются в scoped request templates и coverage cells, поэтому следующий planning round видит новые маршруты без ручного HAR import. Out-of-scope URL пропускаются. Sensitive query values заменяются secret references; POST body создаётся из имён полей с пустыми значениями. Повторный capture не дублирует шаблоны, а формы разных ролей хранятся раздельно. Количество новых шаблонов видно в `run logs` после строки `Browser capture`.

## Sandbox

Проверка доступных backends:

```bash
uv run dnoscanner sandbox doctor
```

Запуск команды в контейнере без сети:

```bash
uv run dnoscanner sandbox run \
  'python:3.12-bookworm@sha256:IMAGE_DIGEST' \
  --budget "$BUDGET_ID" \
  --backend docker \
  --network none \
  -- python --version
```

Команда создаёт workflow с обязательным approval. Используйте возвращённый `action_id`:

```bash
uv run dnoscanner action approve ACTION_ID
```

Scoped network включается явно:

```bash
uv run dnoscanner sandbox run \
  'python:3.12-bookworm@sha256:IMAGE_DIGEST' \
  --budget "$BUDGET_ID" \
  --backend docker \
  --network scoped \
  --max-network-requests 20 \
  --network-rps 1 \
  -- python --version
```

Входные artifacts передаются через повторяемый `--input-artifact UUID`, секреты — через `--secret ID:VERSION`. Неподдерживаемая backend capability останавливает задачу; незаметного перехода на менее изолированный backend нет.

## Workspace tools и TargetProfile

Executable tool описывается `ExtensionManifest` с полем `execution`: pinned image, backend, argv, parser, network и side-effecting. Полный JSON-пример и placeholders находятся в [CLI reference](cli.md#workspace-tools-и-targetprofile).

```bash
uv run dnoscanner tool install ./nuclei.json
uv run dnoscanner tool list
uv run dnoscanner tool run nuclei --version 1.0.0 \
  --target https://target.example --input '{}' --budget "$BUDGET_ID" --wait
```

Каждый `tools.lock` immutable. Planner получает текущие tools через Action Catalog, а action фиксирует lock ID и tool version. Для повторяемого запуска можно передать `--lock` и `--idempotency-key`. Новый tool не требует изменения domain core.

TargetProfile собирается из scope, templates, traffic, observations, coverage и current lock:

```bash
uv run dnoscanner target-profile refresh
uv run dnoscanner target-profile show
```

Planning автоматически обновляет профиль перед round. Полный scanner output остаётся в evidence; в model context попадают только нормализованные observations и компактный профиль.

## Автоматическая регистрация

Для lab mailbox включите Mailpit или IMAP по [инструкции](configuration.md#mailbox). Registration также использует browser и Temporal:

```bash
uv run dnoscanner register run http://127.0.0.1:8080/register \
  --budget "$BUDGET_ID" \
  --role user_a \
  --timeout 300 \
  --wait
```

Действие требует approval. OTP и links извлекаются детерминированно; confirmation link принимается только в scope. CAPTCHA, WebAuthn и anti-bot challenge передаются оператору через operator handoff.

## Findings и отчёты

### Просмотр, submission и verification

```bash
uv run dnoscanner finding list
uv run dnoscanner finding show FINDING_ID
```

Для ручного candidate подготовьте JSON:

```json
{
  "asset_ids": ["ASSET_UUID"],
  "goal_ids": ["GOAL_UUID"],
  "root_cause": "Missing object ownership check",
  "vulnerability_class": "authorization",
  "affected_component": "orders API",
  "title": "Cross-role object read",
  "summary": "User B received user A's object",
  "remediation": "Enforce ownership on every object access",
  "demonstrated_impact": "Private order fields were disclosed",
  "evidence": [
    {"evidence_id": "BASELINE_EVIDENCE_UUID", "role": "baseline"},
    {"evidence_id": "PROOF_EVIDENCE_UUID", "role": "proof"},
    {"evidence_id": "VERIFICATION_EVIDENCE_UUID", "role": "verification"},
    {"evidence_id": "CONTROL_EVIDENCE_UUID", "role": "negative_control"}
  ]
}
```

```bash
uv run dnoscanner finding submit ./finding.json
uv run dnoscanner finding validate FINDING_ID --target-build build-1 --wait
uv run dnoscanner finding retest FINDING_ID PARENT_RUN_ID --target-build build-2 --wait
```

Verifier использует тот же включённый agent provider. До вызова модели Finding Validator проверяет ownership, hashes, quotes, scope, roles и build. Невалидный candidate завершается `inconclusive` без LLM-вызова.

Полный engagement report:

```bash
uv run dnoscanner engagement report --format json,md,html,zip,sarif,har --output ./report
```

### CVSS

Score и severity вычисляются из vector библиотекой. Обоснование и business risk сохраняются отдельно:

```bash
uv run dnoscanner finding severity FINDING_ID \
  --vector 'CVSS:4.0/...' \
  --rationale 'Обоснование технической severity' \
  --business-risk high
```

### Экспорт

```bash
uv run dnoscanner finding export FINDING_ID \
  --format json,md,html,zip \
  --output ./report
```

Результат:

```text
report/finding-FINDING_ID.json
report/finding-FINDING_ID.md
report/finding-FINDING_ID.html
report/finding-FINDING_ID.zip
```

Офлайн-проверка ZIP не требует PostgreSQL или Temporal:

```bash
uv run dnoscanner evidence verify ./report/finding-FINDING_ID.zip
```

Verifier проверяет manifest, ownership, hashes, sizes, exact quotes, duplicate/unsafe paths и ограничения архива. Команда завершается ошибкой для невалидного пакета.

## Source code

Импорт локального read-only snapshot:

```bash
uv run dnoscanner source import /path/to/project --role analyst
```

Команда возвращает `snapshot_id`. Запросы к Python code intelligence:

```bash
uv run dnoscanner source symbols SNAPSHOT_ID 'SessionBroker' --role analyst
uv run dnoscanner source routes SNAPSHOT_ID 'account' --method GET --role analyst
uv run dnoscanner source calls SNAPSHOT_ID 'verify' --role analyst
uv run dnoscanner source dataflows SNAPSHOT_ID 'token' --role analyst
```

Импорт кода не запускает установку зависимостей, build или tests и не расширяет network scope.

## Business Process Graph

Versioned DomainPack описывает actors, resources, workflow transitions и invariants для конкретного engagement:

```bash
uv run dnoscanner domain-pack install ./shop-pack.json
uv run dnoscanner bpg show
```

`engagement_id` внутри pack должен совпадать с текущим контекстом. Pack добавляет покрытие `workflow × transition × role × invariant`; состояния invariant различают assumed, observed, confirmed и refuted.

## External Knowledge

Источник описывается YAML с полями `name`, `kind` и `config`. Поддерживаются PostgreSQL FTS, read-only pgvector mapping и MCP:

```bash
uv run dnoscanner knowledge sources add ./source.yaml
uv run dnoscanner knowledge sources doctor
```

`dsn` и `api_key` из YAML переносятся в vault; в domain config остаются references. Для внешнего MCP query disclosure управляется настройкой источника.

Импорт и поиск документов:

```bash
uv run dnoscanner knowledge import ./report.txt \
  --source SOURCE_ID \
  --title 'Coupon race' \
  --url https://reports.example/1

uv run dnoscanner knowledge search 'coupon refund' \
  --source SOURCE_ID \
  --namespace public \
  --limit 10

uv run dnoscanner knowledge inspect DOCUMENT_ID
```

Внешний report является `third_party_claim`. Команда `knowledge hypothesize` создаёт гипотезу с citation и обязательными success/falsification criteria, но не подтверждает finding текущей цели.

## Context compaction и benchmarks

Сохранённый `PlanningContext` можно обработать без подключения к engagement:

```bash
uv run dnoscanner eval compact ./context.json --output ./compact.json
uv run dnoscanner eval benchmark ./context.json --iterations 100 --output ./benchmark.json
uv run dnoscanner eval profile ./context.json --iterations 100 --output ./profile.txt
```

`eval profile` требует dev-зависимость `pyinstrument`. Метрики помогают сравнить tokens/bytes, длительность и сохранность observation/evidence references.

## Что делать при неопределённом результате

Если side-effecting action получил `unknown_outcome`, остановите engagement и сверьте action ID, executor receipt, connection provenance и evidence с состоянием цели. Таймаут клиента сам по себе не показывает, был ли применён side effect. Порядок действий описан в [operational runbook](operations.md#неизвестный-результат-выполнения).
