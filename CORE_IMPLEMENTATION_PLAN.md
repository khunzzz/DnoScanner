# Core Implementation Plan

> **Архивный документ.** Здесь сохранён план первых этапов core и исходные критерии готовности. Сведения о «текущем» состоянии ниже относятся к моменту составления плана. Для установки используйте [README](README.md), для текущего устройства — [ARCHITECTURE.md](ARCHITECTURE.md), для разработки — [docs/development.md](docs/development.md).

## Context

DnoScanner должен получить маленькое, проверяемое и расширяемое ядро автономного авторизованного пентеста. За основу берём `ARCHITECTURE.md`: ядро управляет состоянием, безопасностью выполнения, доказательствами и завершением, а конкретные сканеры, browser, LLM providers и UI подключаются через SPI.

Текущий пакет `dnoscanner` содержит ранние dataclass-модели конфигурации, `Origin`, `Task`, `Finding` и DNS/scope-проверки. `pyproject.toml` пока не имеет runtime/testing dependencies и объявляет Python `>=3.11`, тогда как architecture baseline задаёт Python 3.12. ARTEX используем как поведенческий референс для dual graph, evidence, policy и anti-loop guards без переноса его кода или зависимости core от Go-проекта.

Статус: этапы 0–6 реализованы. Сквозной acceptance находится в `tests/acceptance/test_core.py`; дополнительно реализованы Composition Root, versioned Extension Registry, DNS/IP revalidation, OpenTelemetry metrics и structured redacted logging.

## Approach

Реализовывать core вертикальными срезами, каждый из которых заканчивается исполняемым сценарием. Сначала зафиксировать инварианты и контракты, затем добавить персистентность и durable execution, после чего подключать автономный planning loop. Это позволит проверять безопасность и восстановление на fake executor до появления реальных сетевых инструментов.

Архитектурный принцип:

```text
pure domain ← application use cases ← ports/SPI ← infrastructure adapters
                                      ↑
                              composition root
```

Использовать паттерны только там, где они устраняют конкретную сложность:

- DDD: явные инварианты, value objects, aggregates и state machines;
- Clean Architecture / Ports & Adapters: независимость domain от Temporal, PostgreSQL, PydanticAI и tool SDK;
- Transactional Outbox + Inbox: надёжная публикация и идемпотентная обработка событий;
- Unit of Work и optimistic concurrency: атомарность и контроль конкурентных переходов;
- Strategy: policy, coverage profiles и verification profiles через версионированные контракты;
- Temporal workflows: durable execution, таймеры, signals и recovery без переноса больших payloads в history.

## Key changes

Создать `CORE_IMPLEMENTATION_PLAN.md` со следующим планом реализации.

### 1. Границы core

Core владеет:

- `Workspace`, `Engagement`, `Goal`, `Scope`, `Policy`, `Budget`;
- `Hypothesis`, `Intent`, `Action`, `Observation`, `ExecutionLedger`;
- asset/exploration/business-process graphs и их provenance;
- `Evidence`, `Finding`, `Coverage`, `CompletionPolicy`;
- operator approvals, lifecycle, idempotency, audit, recovery и versioning;
- портами к хранилищам, workflow runtime, executor, artifact store, secret vault и agent runtime.

HAR/browser/session/replay, sandbox backends, PydanticAI adapter, CLI/Textual/Caido, knowledge/search, mailbox и exporters строятся поверх этих контрактов следующими вертикальными срезами. Core не содержит классов уязвимостей и imports конкретных tool SDK.

### 2. Целевая структура пакета

```text
dnoscanner/
├── domain/
│   ├── ids.py                 # typed IDs, fingerprints
│   ├── common.py              # UTC time, versioning, errors
│   ├── engagement.py          # Workspace/Engagement/Goal/Scope
│   ├── execution.py           # Intent/Action/Observation/Ledger
│   ├── graphs.py              # Asset/Exploration/Business Process Graph
│   ├── hypothesis.py          # Hypothesis/dedup/negative results
│   ├── coverage.py            # CoverageCell/Frontier/CompletionPolicy
│   ├── evidence.py            # immutable Evidence/ArtifactRef
│   ├── finding.py             # Finding и независимые state axes
│   └── policy.py              # PolicyDecision/Budget/Approval
├── application/
│   ├── commands.py            # typed command DTO
│   ├── queries.py             # read-side DTO
│   ├── engagements.py         # create/start/pause/resume/abort
│   ├── intents.py             # propose/accept/dispatch/complete/steer
│   ├── observations.py        # ingestion + graph/coverage update
│   ├── approvals.py           # allow/deny/ask + timeout/revocation
│   ├── verification.py        # candidate validation/retest transitions
│   └── unit_of_work.py        # transaction boundary
├── ports/
│   ├── repositories.py        # только реально нужные aggregates
│   ├── artifacts.py           # content-addressed immutable blobs
│   ├── execution.py           # ActionExecutor, reconciliation
│   ├── workflows.py           # orchestration boundary
│   ├── agents.py              # Planner/Verifier proposals
│   ├── secrets.py             # secret references, без raw values в core events
│   └── events.py              # publisher/subscriber contracts
├── infrastructure/
│   ├── postgres/              # repositories, migrations, outbox/inbox
│   ├── temporal/              # workflows/activities/signals
│   └── artifacts/             # local implementation для walking skeleton
├── contracts/
│   ├── events/                # versioned event schemas
│   └── extensions/            # versioned SPI manifests
├── composition.py             # ручная сборка зависимостей
└── ...                        # существующие CLI/config адаптеры
```

Структура создаётся по мере появления сценариев, без пустых интерфейсов и repository на каждую таблицу. Domain использует immutable Pydantic v2 dataclasses для валидации и сериализации; версионированные boundary schemas используют Pydantic BaseModel, конфигурация — Pydantic Settings, CLI — Click. Текущие `models.py`, `scope.py` и `config.py` постепенно разделяются на чистые решения domain и I/O-адаптеры, чтобы DNS, filesystem и network не попадали в доменные переходы.

### 3. Общие инварианты и контракты

До реализации сценариев зафиксировать:

- все ID типизированы по сущности; случайные идентичности отделены от deterministic fingerprints/idempotency keys;
- время — timezone-aware UTC; clock передаётся в application services;
- каждая mutation имеет `engagement_id`, `actor`, `correlation_id`, `causation_id`, `schema_version` и aggregate version;
- scope имеет `scope_version`, expiry и revocation; решение policy связывается с canonical `action_hash`;
- любой side effect предварительно записывается в execution ledger и получает budget reservation;
- retries используют стабильный idempotency key; неизвестный результат side-effecting action даёт `unknown_outcome`, а не автоматический повтор;
- raw evidence immutable и content-addressed; redacted view является отдельным artifact;
- Temporal history хранит ссылки и компактное состояние, PostgreSQL — доменное состояние/audit, Artifact Store — bytes;
- domain events append-only; доставка outbox at-least-once, обработчики идемпотентны;
- LLM создаёт proposals, программа выполняет validation, dedup, policy, coverage и completion decisions;
- секреты в событиях, Temporal payloads, logs и model context представлены только ссылками/redacted metadata.

### 4. Этап 0 — baseline и проверяемость

**Реализация**

- Выровнять `pyproject.toml` с Python 3.12 и восстановить рабочую package/CLI baseline: сейчас entry point ссылается на отсутствующий `dnoscanner.cli`.
- Добавить стандартные dev-команды для Ruff, строгой типизации и pytest; единые команды должны работать локально и в CI.
- Включить architectural import tests: `domain` не импортирует application/infrastructure, application не импортирует concrete adapters.
- Настроить миграции PostgreSQL, deterministic contract serialization и проверку backwards compatibility событий.
- Создать минимальный Composition Root и fake executor/agent/clock для core acceptance-сценариев.

**Готовность**: чистая установка пакета, статические проверки и минимальный CLI smoke test проходят; dependency rule проверяется автоматически.

### 5. Этап 1 — доменное ядро и state machines

**Реализация**

- Ввести Engagement lifecycle: `draft → ready → running ↔ paused → completed/blocked/aborted` с проверкой допустимых переходов.
- Ввести Intent lifecycle: `proposed → accepted → leased/dispatched → completed/failed/cancelled`, включая lease expiry и steering.
- Разделить Finding на независимые оси: lifecycle, verification (`unverified/confirmed/rejected/inconclusive`) и handling (`open/fixed/reopened/risk_accepted/duplicate`). Убрать зависимость identity от свободного текста summary: использовать `root_cause_fingerprint` и stable asset links.
- Реализовать value objects для canonical scope, goals, action fingerprints, bounded negative results, coverage cells и budget amounts.
- Реализовать Hypothesis с preconditions, experiment, success/falsification criteria, canonical dedup key, close/reopen reason.
- Реализовать узлы/edges asset, exploration и business-process graphs с provenance и evidence references.
- Централизовать invariants в доменных методах; запретить внешнюю произвольную мутацию состояния.

**Готовность**: unit-тесты покрывают каждый разрешённый и запрещённый переход, canonical identity, reopen только при new evidence и невозможность подтвердить finding без доказательств.

### 6. Этап 2 — PostgreSQL, event log, outbox и evidence

**Реализация**

- Добавить миграции для engagements, intents, actions, observations, graphs, hypotheses, findings, evidence metadata, coverage, budgets и execution ledger.
- Для изменяемых aggregates хранить текущее состояние + version; для audit/events использовать append-only таблицы с версионированным JSON payload и индексируемыми metadata.
- Реализовать Unit of Work: aggregate mutation, event и outbox commit выполняются в одной транзакции.
- Добавить optimistic concurrency и unique constraints для idempotency/dedup; конфликт версии возвращает явный доменный ошибочный результат.
- Реализовать outbox relay с retry/backoff и inbox dedup consumers; poison events отправлять в dead-letter с диагностикой.
- Реализовать content-addressed Artifact Store: SHA-256, size, media type, source action, role, timestamps, ACL и immutable metadata. Evidence quotes проверяются по byte ranges/источнику.
- Обеспечить tenant/workspace isolation на уровне repository queries и constraints.

**Готовность**: crash до commit не оставляет частичного состояния; crash после commit не теряет outbox event; повторная доставка не создаёт дубликатов; параллельные writers получают version conflict; hash/size/quote evidence проверяются.

### 7. Этап 3 — policy, approvals, budgets и execution ledger

**Реализация**

- Создать чистый Policy Engine с `allow/deny/ask`, canonical action hash, scope snapshot/version, reason, expiry и versioned approval rules.
- Проверять policy при принятии Intent и повторно непосредственно перед фактическим execution; timeout и unavailable policy — fail closed.
- Реализовать Approval Request с durable состоянием, `once/session/rule` scope, revocation и защитой от применения approval к изменённому action.
- Реализовать Budget Ledger: atomic reserve → actual settle/release для requests, tasks, time, tokens/cost и per-target limits; конкуренция не допускает overspend.
- Реализовать Action/Execution Ledger с состояниями `intended/approved/dispatched/succeeded/failed/unknown_outcome`, attempt history, executor receipt и reconciliation.
- Вынести DNS/IP scope revalidation в execution adapter; сохранять resolved address и scope proof в provenance.

**Готовность**: out-of-scope/revoked/expired action не исполняется; approval timeout не исполняет action; изменённый action требует нового approval; restart между dispatch и receipt не повторяет side effect без reconciliation; конкурентные reservations ограничены бюджетом.

### 8. Этап 4 — Temporal Engagement/Intent workflows

**Реализация**

- Реализовать generic `EngagementWorkflow` и `IntentWorkflow`; бизнес-правила остаются в application/domain, activities выполняют I/O.
- Добавить signals/updates для `pause`, `resume`, `abort`, `steer`, `hint`, `approve`, `deny`; возвращать статусы `accepted/applied/completed`.
- Сделать workflows deterministic: без прямых network/database/clock/random calls; версионировать изменения через Temporal patching.
- Хранить в history только IDs, refs и compact state; большие observations/evidence остаются в stores.
- Добавить heartbeat, lease recovery, activity timeouts/retry policy и защиту от дублирования side effects через ledger/idempotency.
- Добавить Continue-As-New с версионированным snapshot для длинных engagements.
- Связать operator requests с durable timers/signals; повторно проверять action hash и policy после resume.

**Готовность**: worker restart на каждом граничном шаге восстанавливает выполнение; replay совместим со старой history; signals не теряются; повторный activity call не создаёт второй доменный эффект; длинный history-сценарий проходит Continue-As-New.

### 9. Этап 5 — coverage, planning round и завершение

**Реализация**

- Реализовать детерминированный planning round: events → graph delta → coverage → hypotheses dedup → policy/budget → accepted intents.
- Подключить `AgentRuntime` только как порт предложений; одинаковый `state_hash` не вызывает повторный planning request.
- Ввести coverage cells `asset × endpoint × method × role × risk_area` и `workflow × transition × role × invariant` с evidence bounds и явными unknowns.
- Хранить negative results строго в границах `host/path/method/role/parameters` и не приравнивать их к доказательству безопасности.
- Реализовать deterministic CompletionPolicy: `COMPLETED`, `COMPLETED_WITH_GAPS`, `BLOCKED`, `DEGRADED`, `BUDGET_EXHAUSTED`, `ABORTED`.
- Реализовать NoWorkRecovery: проверка async/approvals/leases → coverage gaps → negative-result bounds → capability gaps → operator blocker.
- Добавить anti-stagnation fingerprints для повторных actions/errors/polls/hypotheses, отсутствия новых facts и роста cost без evidence gain.
- Вести Execution/Novelty/Capability Gap ledgers, необходимые для объяснимого следующего решения.

**Готовность**: fake planner с пустым ответом не завершает непокрытый engagement успешно; duplicate intent не порождает второй worker; новые evidence обновляют coverage; неизменный state не вызывает LLM; циклы без новых фактов приводят к pivot/blocked с конкретной причиной.

### 10. Этап 6 — Finding Validator и Verification Workflow

**Реализация**

- Реализовать ingestion finding candidates с отделением observed/inferred/operator/third-party claims.
- Добавить deterministic Validator: engagement/workspace ownership, asset/scope match, artifact hashes/sizes, exact quotes, role/session identity, baseline/proof/verification/negative-control roles и demonstrated-vs-potential impact.
- Добавить Verification Workflow с отдельным Verifier context и минимальным retest через тот же policy/execution ledger.
- Подключить versioned Verification Profile SPI; конкретные классовые профили находятся в extensions.
- Сохранять counterevidence, inconclusive/rejected reasons, reproduction attempts и retest lineage без перезаписи исходных evidence.
- Помечать evidence как `stale` при смене target build/version без изменения исходного verification результата.

**Готовность**: scanner output и LLM narrative остаются candidates; невалидная quote/hash/scope блокирует `confirmed`; независимый retest создаёт новые связанные evidence; rejected/inconclusive содержат машинно-читаемую причину.

### 11. Сквозной core acceptance-сценарий

Собрать локальный стенд на PostgreSQL + Temporal с fake planner и fake side-effecting executor:

1. Создать workspace/engagement, goals, две роли, scoped target и ограниченный бюджет.
2. Предложить duplicate hypotheses и два intents; принять только канонический intent после dedup.
3. Отклонить out-of-scope action; для разрешённого рискованного action получить `ask`, дождаться approval и перепроверить hash/scope.
4. Выполнить action, сохранить observation и immutable evidence, обновить dual graph и coverage.
5. Перезапустить worker между ledger dispatch и executor receipt; доказать отсутствие повторного side effect.
6. Создать finding candidate, отклонить повреждённую evidence quote, затем подтвердить корректный candidate через independent verification и negative control.
7. Повторно доставить события outbox и команды signals; состояние не должно измениться дважды.
8. Исчерпать budget и получить `BUDGET_EXHAUSTED`; отдельный сценарий без новых идей должен завершиться `BLOCKED` или `COMPLETED_WITH_GAPS` с явным списком непокрытых cells.
9. Проверить workspace isolation, audit lineage и отсутствие secret values в событиях/logs/Temporal payloads.

Core считается функционально готовым, когда этот сценарий стабилен при повторных запусках и fault injection, а добавление нового fake executor требует только реализации порта и регистрации в Composition Root.

### 12. Матрица качества и порядок pull requests

Для каждого этапа:

- unit: доменные инварианты, canonicalization, state machines, policy и coverage;
- property-based: сериализация/round-trip, fingerprints, budget conservation и монотонность append-only ledgers;
- integration: PostgreSQL transactions/migrations/outbox, Temporal signals/replay/recovery, Artifact Store integrity;
- contract: versioned events/SPI, backward compatibility и golden fixtures;
- concurrency: leases, duplicate delivery, optimistic versions и atomic reservations;
- security: fail-closed policy, tenant isolation, redaction и untrusted tool/model output;
- architecture: запрещённые imports, отсутствие infrastructure types в public domain contracts;
- observability: structured logs с correlation IDs, metrics для outbox lag, leases, budget, unknown outcomes, planning rounds и coverage.

Предлагаемые PR: baseline → domain kernel → persistence/outbox → evidence → policy/budget/ledger → Temporal workflows → coverage/completion → finding verification → acceptance/hardening. Каждый PR содержит миграции, тесты, обновление контрактов и один проверяемый сценарий; обратно несовместимые изменения событий выпускаются новой schema version.

## Verification текущей задачи

После создания корневого MD-файла:

- прочитать `CORE_IMPLEMENTATION_PLAN.md` целиком и сверить с `ARCHITECTURE.md`, разделами 4, 5, 11, 12, 16–18;
- проверить, что каждый этап содержит реализацию и измеримую готовность, а зависимости идут от domain к adapters;
- проверить наличие сквозных сценариев для scope fail-closed, idempotency, restart recovery, evidence validation, budget exhaustion, coverage gaps и tenant isolation;
- убедиться, что путь файла и названия существующих модулей указаны корректно.

## Assumptions

- Нужен план именно core, а не реализация всего продукта в одном документе.
- Документ сохраняет исходную дорожную карту и фиксирует фактически реализованные этапы.
- `ARCHITECTURE.md` остаётся продуктовым источником истины; при расхождении деталей новый документ уточняет порядок работ, а не заменяет архитектурные решения.
- Python 3.12 принят как целевой baseline согласно архитектуре.
- PostgreSQL, Temporal и content-addressed Artifact Store входят в минимальный durable core; конкретные network tools и LLM providers появляются после проверки core на fake adapters.
