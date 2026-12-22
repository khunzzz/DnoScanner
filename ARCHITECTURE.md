# Архитектура DnoScanner

Этот документ объясняет устройство текущего кода и причины основных решений. Он предназначен разработчикам и людям, которые разворачивают систему. Установка и команды описаны в [пользовательской документации](docs/README.md).

## 1. Задача системы

DnoScanner проводит авторизованное исследование в рамках явного scope и сохраняет проверяемую историю результата.

Архитектура решает пять связанных задач:

1. **Ограничить выполнение.** Каждое активное действие проверяется по scope, policy и budget непосредственно перед исполнением.
2. **Восстанавливаться после сбоя.** Temporal продолжает workflows, а execution ledger не даёт автоматически повторить side effect с неизвестным результатом.
3. **Отделить факты от интерпретации.** Импорт, tool output, browser и оператор создают observations/evidence; LLM создаёт proposals.
4. **Проверить результат независимо.** Finding Validator сверяет ownership, hashes, quotes, scope и роли evidence.
5. **Добавлять инструменты без изменения домена.** Внешние системы подключаются через порты и composition root.

Ключевое правило: вывод модели сам по себе не становится доказательством и не меняет scope.

## 2. Общая схема

```text
CLI / Textual / Management API
              │
              ▼
      Application services
              │
      ┌───────┴────────┐
      ▼                ▼
Domain rules       Temporal workflows
      │                │
      │                ▼
      │             Activities
      │                │
      ▼                ▼
PostgreSQL       Concrete executors
Artifact store   HTTP / browser / sandbox / agents
Secret vault            │
                        ▼
                 Scope-checked target
```

CLI и API вызывают application services. Сервисы применяют доменные правила и записывают состояние. Длительное или активное выполнение передаётся Temporal workflow. Activities выполняют I/O, но повторно используют те же application services и execution ledger.

Большие request/response bodies, screenshots и traces не помещаются в Temporal history. В history передаются IDs и компактное состояние; bytes остаются в artifact store.

## 3. Слои и зависимости

```text
domain
  ↑
application
  ↑
ports ←──── infrastructure adapters
  ↑                ↑
contracts      composition.py
                   ↑
                  CLI
```

На практике зависимости организованы так:

- `dnoscanner/domain/` — immutable Pydantic dataclasses, state machines, scope, policy, budgets, coverage, findings и другие инварианты.
- `dnoscanner/application/` — сценарии использования, транзакционные границы, planning, replay, verification, reporting.
- `dnoscanner/ports/` — protocols для repositories, artifacts, execution, workflows, agents, vault, browser и остальных внешних возможностей.
- `dnoscanner/contracts/` — версионируемые Pydantic DTO для events, Temporal, extensions, protocols и boundary payloads.
- `dnoscanner/infrastructure/` — PostgreSQL, Temporal, HTTP, Playwright, sandboxes, PydanticAI, knowledge, OIDC и другие adapters.
- `dnoscanner/cli_commands/` — тонкий Click-слой: parsing, вызов application service и вывод результата.
- `dnoscanner/composition.py` — ручная сборка конкретных зависимостей.

Domain не импортирует application или infrastructure. Application работает с портами и не импортирует concrete adapters. Эти правила проверяются в `tests/test_architecture.py`.

## 4. Основные компоненты

| Компонент | Ответственность | Основное место в коде |
|---|---|---|
| Engagement Service | Workspace, engagement, goals и lifecycle | `application/engagements.py` |
| Action Service | Intent/action, policy, approvals, budgets | `application/actions.py` |
| Planning Service | Planning round, dedup, state hash, shadow mode | `application/planning.py` |
| Action Catalog | Доступные action schemas, request templates и locked tools для planner | `application/action_catalog.py` |
| Workspace Tools | Валидация manifests, immutable tools.lock и tool submissions | `application/tools.py` |
| Target Profile | Компактная версионированная projection цели и capabilities | `application/target_profile.py` |
| Autonomous Service | Event-driven rounds, verification dispatch и completion | `application/autonomous.py` |
| Observation Service | Observations, graph и coverage updates | `application/observations.py` |
| Replay Service | Request templates и активные replay submissions | `application/replay.py` |
| Browser Surface | Scoped templates и coverage из browser links/forms | `application/browser_surface.py` |
| Session Broker | Сессии, storage state и secret references | `application/sessions.py` |
| Verification Service | Независимая проверка finding candidates | `application/verification.py` |
| Finding Validator | Детерминированная проверка evidence | `application/validator.py` |
| Reporting Service | JSON, Markdown, HTML, ZIP, SARIF и HAR exports | `application/reporting.py` |
| Sandbox Service | TaskSpec, backend selection и network profile | `application/sandbox.py` |
| Watch Service | Incremental snapshot для CLI и remote API | `application/watch.py` |

`CoreContainer` в `composition.py` связывает сервисы, workflows и activity handlers. Новый adapter подключается там, без dependency injection framework.

## 5. Жизненный цикл активного действия

```text
Operator или Planner
  → Intent proposal
  → canonical action + action hash
  → policy: allow / deny / ask
  → budget reservation
  → execution ledger: intended / approved / dispatched
  → повторная проверка scope и approval
  → concrete executor
  → receipt / unknown_outcome
  → Observation + immutable Evidence
  → graph и coverage update
  → budget settle / release
```

Важные инварианты:

- approval привязан к action hash; изменение action требует нового решения;
- expired или revoked scope запрещает выполнение;
- timeout оператора не означает allow;
- retry использует стабильный idempotency key;
- autonomous planner не перезапускает одинаковые action fingerprint и assets после terminal state;
- abort autonomous workflow уведомляет активные child workflows и отменяет ожидающие approvals;
- side effect с неизвестным исходом получает `unknown_outcome`, после чего требуется reconciliation;
- DNS/IP revalidation выполняется на execution boundary;
- resolved target и фактический connected endpoint сохраняются в provenance;
- aggressive noise profile требует approval.

Доменные реализации находятся в `domain/policy.py`, `domain/budget.py`, `domain/ledger.py` и `domain/noise.py`.

## 6. Temporal workflows

Основные workflows:

- `EngagementWorkflow` — lifecycle engagement;
- `IntentWorkflow` — approval, dispatch, execution и completion одного intent;
- `VerificationWorkflow` — проверка finding;
- `AutonomousWorkflow` — planning rounds, event wake-ups, heartbeat fallback, verification children, pause/resume/abort.

Файлы находятся в `dnoscanner/infrastructure/temporal/`.

Workflow code должен быть детерминированным: network, database, wall clock и random выполняются в activities или application services. IDs, correlation/causation и версии схем позволяют связать workflow history с доменным audit log.

Temporal отвечает за восстановление execution. PostgreSQL event log отвечает за доменный audit, поиск и live snapshots. Одно не заменяет другое.

## 7. Хранение данных

### PostgreSQL

PostgreSQL хранит текущее состояние aggregates, versions, append-only events, outbox/inbox, execution records, request templates, sessions и metadata.

Unit of Work объединяет aggregate mutation, event и outbox commit в одну транзакцию. Optimistic concurrency обнаруживает параллельные изменения. Outbox использует at-least-once delivery, поэтому consumers должны быть идемпотентными. Poison events попадают в dead-letter.

Миграции лежат в `infrastructure/postgres/migrations/` и применяются с checksums под advisory lock.

### Artifact Store

Локальная реализация использует content addressing:

```text
bytes → SHA-256 + size + media type + ACL + provenance → immutable artifact
```

Raw evidence не перезаписывается. Redacted evidence — отдельный artifact. Общее содержимое может иметь несколько владельцев, поэтому retention проверяет оставшиеся references.

### Secret Vault

Локальный vault шифрует секреты через AES-GCM. Master key находится в `DNOSCANNER_VAULT_ROOT/master.key`. Secret access разделён на reference, structure и material; material доступен только перечисленным capabilities.

В events, Temporal payloads, logs, search indexes и model context передаются references или redacted metadata. Backup содержит key fingerprint, но не master key.

## 8. Scope и изоляция

Scope содержит:

```text
version
authorization_confirmed
HTTP origins
TCP host:port targets
allowed IP networks
optional expiry / revocation
```

HTTP origin сравнивается как scheme + normalized host + effective port. Наличие hostname в scope недостаточно: при подключении проверяются resolved addresses и redirects. Third-party CDN или внешний knowledge service не входят в target scope автоматически.

Workspace разделяет данные клиентов. Remote API проверяет grants до DB/Temporal calls. External documents получают namespace, trust classification и provenance; `third_party_claim` не превращается в evidence текущей цели.

## 9. Planning и автономный цикл

```text
Events и observations
  → graph delta
  → coverage update
  → deterministic analysis
  → hypotheses и dedup
  → policy / budget
  → accepted intents
  → execution
  → новые observations / evidence
  → следующий round
```

`PlanningState` хранит state hash. Повторный вызов с неизменным состоянием не создаёт новый LLM request без `--force`. `worker run` публикует значимые domain events из PostgreSQL outbox как Temporal signals; bursts coalesce в одно wake-up. После завершённых intents или verifications следующий round выполняется сразу, а heartbeat остаётся fallback.

`PlanningService` сначала предлагает deterministic coverage-first actions: начальный browser capture и baseline replay для unexplored templates. В этот контур входят безопасные методы и POST только из browser-form evidence; policy и approval применяются через общий execution path. LLM вызывается после исчерпания этих cells, а shadow mode пропускает deterministic execution.

`ActionCatalog` добавляет в контекст только доступные action kinds, JSON Schemas и реальные request template references. PydanticAI adapter отклоняет unknown actions, невалидные parameters и чужие template IDs до создания domain intent.

`ContextCompiler` заново собирает `ContextPacket` из role, goals, constraints, coverage, observations, evidence references и allowed tools. Intent и constraints сохраняются при token trimming. Повторные observations и artifact slices дедуплицируются; compaction metrics измеряют сохранность references.

Shadow round вызывает provider и записывает telemetry, но не создаёт hypotheses и intents.

### Coverage

Используются два вида ячеек:

```text
asset × endpoint × method × role × risk_area
workflow × transition × role × invariant
```

Negative result действует только в своих host/path/method/role/parameters границах. Отсутствие finding не доказывает отсутствие уязвимости. CompletionPolicy различает успешное завершение, gaps, blockers, degraded state и budget exhaustion.

### Agent roles

Код поддерживает planner, analyst, verifier и FreeHand runtime. DomainPack и Business Process Graph добавляют бизнес-переходы и invariants без списка классов уязвимостей в core.

## 10. Findings и evidence

Finding имеет три независимые оси:

```text
lifecycle:    draft / candidate / validating / completed
verification: unverified / confirmed / rejected / inconclusive
handling:     open / fixed / reopened / risk_accepted / duplicate
```

Это позволяет, например, сохранить технически подтверждённую находку после исправления или отметить риск принятым без изменения прошлого verification результата.

Перед `confirmed` проверяются:

- evidence существуют и принадлежат нужному engagement;
- artifact hashes и sizes совпадают;
- exact quotes находятся в указанных источниках;
- assets, role и session не смешаны;
- proof соответствует актуальному scope;
- baseline, verification и negative control удовлетворяют профилю;
- demonstrated impact отделён от потенциального;
- counterevidence и reproduction attempts сохранены.

Planner может создать candidate только со ссылками на существующие assets, goals и evidence. Autonomous workflow запускает `VerificationWorkflow` для новых и восстановленных candidates. Concrete verifier получает redacted, bounded evidence после детерминированной валидации. Подтверждение finding атомарно записывает goal proofs для связанных goals; следующий planning round вычисляет completion без дополнительного LLM-вызова.

Retest создаёт новые evidence и lineage. Смена target build помечает старые evidence как stale, не переписывая прошлый результат.

CVSS score вычисляется детерминированной библиотекой из vector. Rationale и business risk хранятся отдельно. Evidence ZIP имеет manifest и проверяется офлайн без запущенного DnoScanner.

## 11. Executors и sandbox

Общий execution route выбирает adapter по action kind:

- HTTP replay — `httpx`, включая HTTP/2;
- WebSocket/SSE — protocol adapters;
- browser — Playwright host или sandboxed executor;
- shell — Docker, gVisor или Firecracker;
- locked tools — generic manifest executor поверх того же sandbox path;
- registration — browser + mailbox provider.

Sandbox TaskSpec содержит pinned image digest, command, targets, resources, timeout, secret references и network profile. Docker/gVisor profile использует read-only root, non-root UID, dropped capabilities, resource limits и `network=none` или scoped egress.

Scoped egress вынесен в отдельный proxy. Он повторно проверяет DNS/IP, ограничивает CONNECT и сохраняет sanitized audit. Firecracker использует отдельные kernel/rootfs и integrity hashes. Если backend не поддерживает capability, задача останавливается.

## 12. Extensions и внешние знания

Порты в `dnoscanner/ports/` образуют SPI для agents, sandboxes, browser, auth/session, artifacts, knowledge, mailbox, source, secrets и других интеграций.

Extension manifest фиксирует:

```text
api_version / name / version
capabilities
input/output JSON Schemas
resource needs / platforms
image digest / compatibility range
validation and canary commands
```

Публикация проходит schema/static checks, sandboxed validation, canary и rollback states. Resolved versions фиксируются, чтобы live update не менял уже исполняющийся сценарий.

Для executable tools manifest дополнительно содержит backend, argv без shell, output parser, network profile, timeout и side-effecting flag. Workspace сохраняет immutable `ToolLock`: каждая ревизия содержит canonical manifests и SHA-256. `tool run` и planner action хранят `lock_id`, name и version, поэтому обновление current lock не влияет на уже выбранный action. `GenericToolExecutor` преобразует его в обычный sandbox `TaskSpec`; raw outputs сохраняются как evidence, а Nuclei/Nmap/httpx/ffuf parsers создают bounded observations без передачи полного output модели.

`TargetProfile` — пересчитываемая projection scope, origins, protocols, roles, risk areas и capabilities. Она версионируется по semantic state hash и добавляется в planner context отдельной компактной секцией.

Knowledge adapters поддерживают PostgreSQL FTS, pgvector schema mapping и MCP JSON-RPC. Secrets источников хранятся как vault references. Внешние запросы имеют отдельный disclosure policy.

## 13. Management API и workers

`worker run` запускает Temporal worker с общей task queue.

`worker serve` поднимает FastAPI management API с OIDC, workspace grants и ролями viewer/operator/worker/admin. mTLS поддерживает client CA и optional CRL. API предоставляет watch/control и worker enrollment/heartbeat/drain operations.

Для production TLS/OIDC, database, artifacts, vault и workers разворачиваются как согласованный контур. Чек-лист находится в [production-readiness](docs/production-readiness.md).

## 14. Наблюдаемость и эксплуатация

Structured logs и events используют correlation IDs. `configure_logging` в `dnoscanner/telemetry.py` подключается при старте CLI и пишет `JsonLogFormatter` (NDJSON) или `ConsoleLogFormatter` в stderr, чтобы не смешивать с `--json` stdout. Context variables (`bind_log_context`) связывают planning, analyst и Temporal activities по `correlation_id`, `engagement_id` и `action_id`. Форматтеры и события маскируют секреты (`redact_text`/`redact_value`).

Ошибки LLM не маскируются пустыми результатами: analyst возвращает типизированный `AnalystExecutionError` и событие `brief.failed`, planner заполняет `failure_reason` (включая HTTP status/body и timeout) и переводит round в `degraded`, verifier сохраняет `inconclusive` с причиной в `notes` и warning-логом. Отдельно от stderr-логов PostgreSQL domain event log остаётся персистентным audit/потоком для `run logs`. OpenTelemetry metrics включаются через OTLP/HTTP endpoint. Raw HTTP/DB auto-instrumentation и raw payload attributes не применяются.

Operational механизмы:

- outbox dead-letter inspection/retry;
- `unknown_outcome` reconciliation;
- retention по artifact role;
- cleanup ledger;
- encrypted workspace backup;
- clean-environment restore с проверкой migration checksums и vault key fingerprint;
- remote worker drain/offline lifecycle.

Команды и порядок действий приведены в [runbook](docs/operations.md).

## 15. Проверка архитектуры

| Уровень | Что проверяется |
|---|---|
| Domain unit tests | State machines, scope, policy, budget, coverage, fingerprints |
| Property tests | Serialization, invariants, budget conservation, untrusted inputs |
| Contract tests | Golden schemas, events, extension manifests |
| PostgreSQL integration | Transactions, migrations, outbox, tenant isolation |
| Temporal integration | Signals, replay, restart recovery, unknown outcomes |
| Protocol integration | HTTP/2, WebSocket, SSE, DNS и SMTP |
| Capability tests | Docker, browser, Firecracker, Caido на подготовленном окружении |
| Architecture tests | Запрещённые imports и независимость domain/application |

Команды запуска описаны в [development](docs/development.md). Полный 17-шаговый продуктовый acceptance-сценарий остаётся отдельным критерием и не считается завершённым только потому, что проходят component tests.

## 16. Как вносить архитектурное изменение

1. Сформулировать пользовательский сценарий и инвариант, который должен сохраняться при сбое.
2. Определить, относится ли правило к domain или это I/O на application/adapter boundary.
3. Добавить или изменить порт только при наличии реального сценария.
4. Подключить реализацию в `composition.py`.
5. Добавить тест на нормальный путь, запрещённый переход и повтор/восстановление там, где это применимо.
6. Обновить contracts и миграции с учётом совместимости.
7. Обновить пользовательскую документацию и эту схему, если изменился поток данных или граница ответственности.

Исторический план первых core-этапов сохранён в [CORE_IMPLEMENTATION_PLAN.md](CORE_IMPLEMENTATION_PLAN.md). Актуальным описанием архитектуры служит текущий документ.
