# DnoScanner Architecture

Статус: реализованы core, web/browser, sandbox/scoped egress/Firecracker, autonomous/FreeHand modes, reporting/offline verification, BPG/DomainPacks, External Knowledge, adaptive registration с mailbox/OTP, Textual watch, Caido proxy/GraphQL integration и measured context compaction. Следующий срез — multi-tenant hardening, remote workers, restore drills и benchmark suite.

## 1. Цель

CLI-first система автономного авторизованного пентеста, которая:

- принимает scope, HAR, browser storage states, credentials и тестовые роли;
- непрерывно исследует web/infra до выполнения goals/coverage или исчерпания бюджета;
- даёт агентам shell, browser, MCP и custom tools через capabilities;
- сохраняет выполнение, память, evidence и operator interactions;
- работает локально или на удалённых workers без смены CLI;
- позволяет добавлять agents, skills, auth adapters и protocol codecs без изменения core;
- подтверждает находки независимо и не выдаёт вывод LLM за доказательство.

## 2. Технологические решения

| Слой | Решение |
|---|---|
| Основной язык | Python 3.12 |
| Durable execution | Temporal |
| Agent/LLM runtime | PydanticAI за собственным `AgentRuntime` |
| Доменное состояние | PostgreSQL |
| CLI | Click |
| Интерактивный терминал | Textual, команда `run watch` |
| Browser | Playwright, headless по умолчанию |
| Sandbox | общий `SandboxProvider`: Docker, gVisor, Firecracker |
| Search | PostgreSQL FTS + trigram, опционально pgvector |
| Tracing | OpenTelemetry; внешние backends через exporters |
| Local management API | Unix socket |
| Remote management API | HTTPS или SSH tunnel |

Temporal выбран из-за durable workflows, activities, timers, Signals/Updates, task queues и remote workers. LangGraph остаётся возможной реализацией agent reasoning, но не заменяет серверный execution layer.

PydanticAI используется для model abstraction, structured outputs и MCP. Его Temporal integration превращает model/tool/MCP calls в activities. Контракты DnoScanner не зависят от конкретного agent framework.

## 3. Компоненты

```text
CLI / Textual / Caido
        │ local или remote API
        ▼
DnoScanner API
        ├── Temporal Client
        ├── PostgreSQL
        ├── Artifact Store
        └── Secret Vault
        ▼
Temporal EngagementWorkflow
        ├── PlannerActivity
        ├── IntentWorkflow
        │     ├── AgentTurnActivity
        │     ├── ToolActivity → SandboxProvider
        │     ├── ObservationActivity
        │     └── VerificationWorkflow
        ├── Session Workflows
        └── ReporterActivity

Temporal task queues:
  agents / browser / gvisor / firecracker / reverse / llm-local
```

Temporal history отвечает за execution recovery. Доменный event log в PostgreSQL отвечает за audit, поиск и live CLI.

Большие payloads и raw evidence в Temporal не помещаются. Длинные workflows периодически используют Continue-As-New с версионированным компактным состоянием.

## 4. Агенты и capabilities

Базовые роли:

- `Main` — natural-language интерфейс оператора;
- `Engagement Analyst` — OSINT, бизнес-цели, threat model и приоритеты исследования;
- `Planner` — глобальный план, hypotheses и coverage;
- `Worker` — универсальное исполнение intent;
- `Critic` — независимая критика дорогих/рискованных предложений;
- `Verifier` — проверка finding candidates;
- `Reporter` — отчёты без network tools;
- `Retester` — воспроизведение конкретной находки;
- `Consolidator` — candidates на consolidation памяти;
- `Auth Researcher` — сложные login/refresh flows;
- `Reverse Engineer` — бинарные протоколы и generated tools.

Начальные пределы: один Planner, три Workers, до четырёх одновременных LLM-вызовов на engagement. Остальные роли запускаются по событиям.

Роль задаёт ответственность и default tools. Любой агент может получить дополнительные capabilities:

```text
sandbox.shell
browser.use
traffic.read
graph.read/propose
mcp.invoke
secrets.reference/structure/material
tools.author
oast.use
```

Execution всегда получает sandbox, network, secret и budget policy. Исследовательские техники внутри разрешённого контура не ограничиваются искусственно.

Custom agent добавляется через versioned `AgentSpec`. Generic Temporal workflow интерпретирует spec, поэтому новый агент не требует нового workflow class.

### Extension SPI

Все внешние системы подключаются через стабильные версионированные интерфейсы:

```text
AgentRuntime       ModelProvider      ToolAdapter
SandboxProvider    BrowserEngine      AuthStrategy
SessionStore       SecretVault        MailboxProvider
ArtifactStore      SearchIndex        StateStore
TrafficSink        FindingExporter    ApprovalChannel
OOBProvider        Notifier           ProtocolCodec
KnowledgeProvider  EmbeddingProvider  DocumentImporter
SourceProvider     CodeIntelligence   PayloadEncoder
```

Каждый extension manifest объявляет `api_version`, capabilities, input/output JSON Schemas, resource needs, supported platforms, image digest и compatibility range.

Registry поддерживает discover/health/version negotiation. Несовместимая версия не загружается. Конкретный engagement закрепляет resolved extension versions; live update не меняет исполняющийся workflow.

Новый адаптер добавляется через пакет и CLI без изменения core. Исполнение непроверенного extension проходит через sandbox и policy. Встроенные и внешние адаптеры используют одинаковый SPI.

### Маленькое ядро

Ядро работает только с универсальными понятиями:

```text
Engagement / Goal / Action / Observation / Evidence
Asset / Actor / Resource / State / Transition / Invariant
Hypothesis / Intent / Finding / Coverage / Budget / Policy
```

Оно не импортирует Nmap, Playwright, Caido, Ollama, конкретные sandbox SDK и не содержит классов уязвимостей. Эти зависимости находятся в adapters и packs.

Dependency rule:

```text
pure domain ← application services ← SPI adapters ← extension packs
```

Core не импортирует adapters. Composition Root явно связывает реализации. Dependency injection framework не нужен.

SPI описывается как стабильный контракт, но реализации добавляются через сквозные сценарии. Не создаются спекулятивные abstraction layers для гипотетических возможностей.

Качество кода ограничивается архитектурными проверками: запрещённые imports, typed contracts, migrations, compatibility tests и отсутствие обхода SPI. Количество строк само по себе не является метрикой; метрикой являются число понятий ядра, coupling и стоимость добавления нового adapter.

AgentSpec ограничен декларативной конфигурацией. Нестандартная логика custom agent выносится в sandboxed code extension, чтобы generic workflow interpreter не превращался в второй язык программирования.

### FreeHand Worker mode

По результатам [Microsoft FreeHand](https://microsoft.github.io/FreeHand/) Worker имеет shell-first режим с model-selected scripts/timeouts, writable `/work/memory` и meter. Каждая команда остаётся отдельной durable sandbox/Temporal action с budget, scope, evidence и recovery. Запуск требует явного `--authorized`; `approval_exempt` применяется только внутри этого operator-approved режима.

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> freehand run "Исследовать coupon/refund workflow" --budget <budget-id> --image python:3.12-bookworm@sha256:<digest> --backend gvisor --network scoped --authorized
dnoscanner eval compare --freehand ./freehand.json --planning ./planning.json
```

`eval compare` сравнивает tokens, latency, cost, actions, evidence count и completion по сохранённым JSON results. Изменения writable memory сохраняются как sensitive immutable evidence, тогда как domain events содержат только counts и telemetry.

## 5. Autonomous loop

### Состояние

```text
Goals
Coverage Frontier
Hypothesis Ledger
Active Intents
Execution Ledger
Negative Results
Capability Gaps
Novelty Ledger
Budgets
```

### Итерация

```text
events
→ graph update
→ coverage update
→ deterministic detectors
→ capability-gap analysis
→ hypothesis generation/refinement
→ dedup/critic
→ policy/budget
→ execution
→ observations/evidence
→ independent verification
→ следующий planning round
```

Planner запускается по graph delta и heartbeat. Неизменный state hash не вызывает новый LLM request. До четырёх новых intents принимается за round.

### Coverage

Базовая ячейка:

```text
asset × endpoint × method × role × risk_area
```

Закрытие ячейки требует evidence с границами наблюдения. Отсутствие finding не означает отсутствие уязвимости. Route discovery требует отдельного доказательства полноты, а не нескольких 404.

### CompletionPolicy

Planner лишь предлагает завершение. Программа определяет:

- `COMPLETED` — goals доказаны, обязательный coverage выполнен;
- `COMPLETED_WITH_GAPS` — остаточные зоны явно перечислены;
- `BLOCKED` — нужны approval/operator/capability;
- `DEGRADED` — недоступны необходимые providers/tools;
- `BUDGET_EXHAUSTED`;
- `ABORTED`.

### NoWorkRecovery

Если работы нет, но goals/coverage не выполнены:

1. Проверить pending async operations, approvals и leases.
2. Найти deterministic coverage gaps.
3. Пересмотреть границы negative results.
4. Расширить поиск по traces/artifacts.
5. Сменить класс гипотез или модель.
6. Подключить Auth/Reverse Researcher при capability gap.
7. Запросить оператора с конкретным blocker.

Отсутствие идей у LLM не превращается в успешное завершение.

### Anti-stagnation

Отслеживаются:

- normalized action fingerprints;
- одинаковые tool failures;
- poll/sleep loops;
- одинаковые response structure hashes;
- отсутствие новых facts;
- повторные hypotheses;
- рост cost без evidence gain;
- refresh loops без изменения session state.

Повторная ошибка или poll loop вызывает pivot/operator handoff. Два цикла без новых фактов вызывают смену стратегии, а не `COMPLETED`.

Начальное распределение бюджета: 65% на углубление leads, 20% на coverage frontier, 15% на альтернативные стратегии. Значения калибруются через eval.

### Business Process Graph

Для бизнес-логики asset graph недостаточен. С ним связывается отдельная модель:

```text
Actor / Tenant / Resource / Action / State / Transition
Ownership / Capability / ValueFlow / Invariant / Timeline
```

Примеры invariant:

```text
actor может читать resource только при ownership(actor, resource)
coupon можно погасить один раз на account
order.paid → refund не должен снова делать coupon доступным
balance не может стать отрицательным
approval нельзя получить до завершения verification
tenant_id из request не должен менять авторизацию actor
```

Источники модели: HAR, browser workflows, API schemas, JS, docs, operator knowledge, reverse engineering и observed responses. LLM-created invariant имеет статус `assumed`; `observed` и `confirmed` требуют evidence.

### Engagement Analyst

Один агент с OSINT/business/threat-model skills строит и обновляет `EngagementBrief`:

```text
Business:
  продукт, источники дохода, критичные операции, роли, tenants
  ценные данные, интеграции, доверенные стороны, regulatory constraints

Threat model:
  actor profiles, security boundaries, high-value assets
  abuse cases, preconditions, business invariants, impact hypotheses

Research:
  public docs, API specs, status/support pages, public repositories
  mobile/desktop artifacts, certificates/DNS и другие разрешённые sources
  bug bounty reports и похожие продукты через KnowledgeProvider

Output:
  Business Process Graph
  Attack Surface Map
  Risk-prioritized Research Queue
  Coverage Profile и явные Unknowns
```

OSINT network access отделён от target scope: публичный поиск не даёт права на активное сканирование third-party infrastructure. Все внешние утверждения сохраняют source/confidence. Противоречия и неизвестные бизнес-правила выносятся через `ask_operator`.

Приоритет направления строится из ценности операции, вероятности abuse case, exposure, preconditions, стоимости проверки и имеющихся evidence. Агент не создаёт findings; он предлагает Planner исследования и объясняет ожидаемый эффект.

Примеры ориентиров:

- shop: payment, refund, coupon, price, stock, settlement;
- SaaS: invitations, roles, tenants, domains, API keys, billing;
- финансовый сервис: limits, approvals, signing, transaction ordering;
- интеграционный сервис: webhooks, signing, replay, partner identity.

Analyst запускается при bootstrap и новых существенных facts, а не непрерывно. Дешёвые модели извлекают candidates; итоговый threat model проходит schema validation и operator review по policy.

CLI (`--workspace` и `--engagement` принимают UUID текущего контекста):

```bash
dnoscanner brief run
dnoscanner brief show
dnoscanner threat-model show
dnoscanner research queue
dnoscanner brief annotate "..."
dnoscanner run once --budget <budget-id>
dnoscanner run auto --budget <budget-id>
```

### Business logic loop

```text
workflow discovery
→ actors/resources/states/transitions
→ invariant candidates
→ counterexample hypothesis
→ минимальный stateful experiment
→ evidence и negative control
→ invariant подтверждён/опровергнут/уточнён
→ новый coverage frontier
```

Проверяются любые векторы: ordering, replay, race, ownership, tenancy, quota, price/value manipulation, workflow skipping, long-running transaction, offline/online conflict, role/state confusion и цепочки нескольких действий.

OWASP classes служат источником идей, а не whitelist. Агент может сформулировать произвольную гипотезу, создать новый tool/codec и выполнить разрешённый custom experiment. Core не содержит списка допустимых уязвимостей.

Stateful model-based/property-based runners подключаются как extensions. Они строят последовательности действий, negative controls и cleanup; сами по себе не подтверждают находку.

Coverage дополнительно учитывает:

```text
workflow × transition × role × invariant
```

Product-specific знания сохраняются в versioned `DomainPack`. DomainPack может включать workflow maps, invariants, generators, verification profiles и references, но не меняет core.

Реализованный декларативный DomainPack проецирует actor/resource/workflow/state/transition/invariant в Business Process Graph и создаёт `workflow × transition × role × invariant` coverage. Invariant assessments требуют evidence и сохраняют assumed/observed/confirmed/refuted состояния.

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> domain-pack install ./shop-pack.json
dnoscanner --workspace <workspace-id> --engagement <engagement-id> bpg show
```

### Ralph lesson

Каждый planning round и независимый intent получает свежий скомпилированный контекст. Состояние живёт в graph/event/artifact stores. Используется дисциплина fresh context и внешней памяти, но не бесконечный shell loop.

## 6. Hypotheses, дедупликация и sharing

Hypothesis содержит:

- statement;
- asset/role/risk/action class;
- supporting observations;
- preconditions;
- minimal experiment;
- success/falsification criteria;
- cost/risk;
- status и close reason.

Canonical identity строится из нормализованных полей. Semantic dedup через LLM является advisory. Разные assets или роли не склеиваются из-за похожего текста.

In-flight duplicate не создаёт второго worker: новая информация добавляется через `steer`, `attach_evidence` или `send_message`.

Закрытая гипотеза открывается только с `new_evidence` и `reopen_reason`. Negative result действует только в записанных `host/path/method/role/parameters` границах.

Агенты делятся информацией через:

- asset/exploration graph;
- typed event subscriptions;
- shared read-only policy blocks;
- поиск worker traces;
- versioned `HandoffPacket`;
- curated reusable knowledge.

Свободный agent-to-agent chat не является каналом синхронизации состояния.

## 7. Контекст и качество LLM

`ContextPacket` собирается заново:

```text
role + intent + operator goal/constraints
+ scope + graph delta + coverage gap
+ relevant observations + negative history
+ skill + allowed tools + evidence refs
+ state_version + token budget
```

Правила:

- intent и operator constraints не удаляются compaction;
- `observed`, `inferred`, `target_claim`, `operator_input`, `verified` различаются схемой;
- claims содержат evidence IDs и точные цитаты;
- программа проверяет ownership, цитаты, asset, state version и scope;
- finding без verification остаётся `candidate/inconclusive`;
- Verifier получает raw evidence без убедительного рассказа автора;
- никакой важный факт не существует только в transcript.

Static prompt не содержит timestamps и меняющихся paths. Секции и tool schemas имеют стабильный порядок для provider cache.

LLM telemetry записывает model/prompt/compiler versions, размеры секций, tokens/cache/cost, state hash и validated outcome.

Реализованный `ContextCompiler` формирует стабильные sections и immutable `context_hash`, приоритизирует evidence, связанные с goals/coverage/observations, и включает только redacted/public text slices. Token-budget trimming сохраняет goals, constraints, coverage и evidence references. PydanticAI adapter использует typed proposal DTO и проверяет asset/observation ownership.

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> plan round --shadow
```

Shadow round пишет `planning.shadow_completed` с model/context/tokens metrics, но не создаёт hypotheses, intents и не изменяет PlanningState. Provider по умолчанию выключен.

Context Compiler детерминированно объединяет повторные observations с сохранением всех source observation/evidence IDs и убирает artifact slices с повторным SHA-256. `ContextOptimization` измеряет фактические prompt bytes/tokens до и после, duration, observation/evidence reference recall и artifact-content recall. Метрики входят в planning events и OpenTelemetry; compaction quality gate требует recall=1.0 и неизменные non-compacted sections. Сохранённый контекст можно измерить через `dnoscanner eval compact ./context.json --output ./compact.json`, `dnoscanner eval benchmark ./context.json --iterations 100 --output ./benchmark.json` и `dnoscanner eval profile ./context.json --output ./profile.txt`.

OpenTelemetry SDK metrics включается через `DNOSCANNER_TELEMETRY__METRICS_ENDPOINT=http://<collector>:4318`; service name и export interval задаются через `DNOSCANNER_TELEMETRY__SERVICE_NAME` и `DNOSCANNER_TELEMETRY__EXPORT_INTERVAL_MS`. HTTP/DB auto-instrumentation и raw payload attributes не используются.

Provider profiles поддерживают local, OpenRouter, DeepSeek, GLM и Kimi, включая Kimi Code и GLM Coding Plan subscriptions. Remote providers требуют `DNOSCANNER_AGENTS__ALLOW_TARGET_DATA=true`; API key передаётся как SecretStr. Официальные subscription endpoints: [Kimi Code](https://www.kimi.com/code/docs/en/) и [GLM Coding Plan](https://docs.bigmodel.cn/cn/coding-plan/tool/others). OpenRouter использует [OpenAI-compatible API](https://openrouter.ai/docs/guides/features/compatibility).

```bash
export DNOSCANNER_AGENTS__ENABLED=true
export DNOSCANNER_AGENTS__KIND=kimi-subscription  # openrouter/deepseek/glm/kimi/glm-subscription/local
export DNOSCANNER_AGENTS__MODEL=k3.1-pro
export DNOSCANNER_AGENTS__API_KEY=<key>
export DNOSCANNER_AGENTS__ALLOW_TARGET_DATA=true
dnoscanner model doctor
```

### Экономика качества

Стоимость управляется через `cost_per_verified_finding`, `cost_per_covered_cell`, tokens и requests, а не только общий token budget.

Правила:

- deterministic detectors и validators работают без LLM;
- dedup/clustering выполняются до генерации или verification;
- полный run history не передаётся Planner/Verifier;
- artifact slices загружаются по необходимости;
- cheap model может создавать constrained candidates;
- strong model используется для сложного planning и независимой проверки по policy;
- informational observations не получают дорогой LLM verification;
- high-impact/ambiguous candidates получают более строгий verification и retest;
- повторный planning на неизменном state hash не выполняется;
- модельный output кешируется только по полному immutable input hash и явной cache policy.

Verification effort зависит от класса, риска, неоднозначности и стоимости retest. Удешевление принимается только при сохранении validated recall, precision, evidence recall и coverage на benchmark suite.

## 8. Память и поиск

| Слой | Содержимое | Правила |
|---|---|---|
| Working | ContextPacket | Временный, пересобираемый |
| Episodic | Actions, traces, errors, operator events | Immutable append-only |
| Semantic | Assets, facts, roles, capabilities, findings | Provenance, validity, confidence |
| Procedural | Skills, adapters, codecs, tools | Versioned extensions |
| Reflective | Summaries, digests, lessons | Source IDs, отдельные candidates |
| Secret | Credentials, tokens, storage states | Отдельный vault |

Facts имеют `observed_at`, `valid_from/to`, `status`, `source`, `evidence_ids` и `superseded_by`.

Retrieval:

```text
ACL/engagement/task/role filters
→ exact IDs/URLs/hashes
→ graph neighborhood
→ PostgreSQL FTS/trigram
→ optional vector search
→ Reciprocal Rank Fusion
→ intent-aware rerank
→ bounded evidence slices
```

Secrets не индексируются. FTS/vector/summary indexes перестраиваются из основных записей.

### External Knowledge

Внешние знания подключаются через `KnowledgeProvider`:

```text
KnowledgeProvider
├── capabilities() / health()
├── search(QuerySpec) -> KnowledgeHits
├── fetch(document_id, range) -> DocumentSlice
├── citations(document_id)
└── optional sync/materialize policy
```

Адаптеры:

- `PgvectorKnowledgeAdapter` — существующая база с BGE-M3 через configurable schema mapping;
- `MCPKnowledgeAdapter` — внешний knowledge/search MCP;
- `DocumentImporter` — bug bounty reports, methodology, CVE/CWE, internal writeups;
- `EmbeddingProvider` — локальный BGE-M3 или другой явно сконфигурированный embedding service.

Ядро не знает pgvector schema и не вызывает BGE-M3 напрямую. Предпочтителен read-only federated query к существующей базе; local materialization включается только по необходимости и имеет отдельный sync cursor. Dual-write без владельца данных не используется.

Каждый vector index содержит `embedding_space_id`: model/version, dimensions, normalization и distance metric. Векторы разных embedding spaces не смешиваются. Смена модели создаёт новый index/space, а не перезаписывает старый.

Реализованы PostgreSQL FTS source, read-only pgvector schema mapping и MCP JSON-RPC provider. Documents имеют namespace/trust/content hash, redacted search text и citations. Non-local query disclosure требует `allow_external_query=true` в source config. DSN/API keys сохраняются только как vault references.

```bash
dnoscanner --workspace <workspace-id> knowledge sources add ./source.yaml
dnoscanner --workspace <workspace-id> knowledge sources doctor
dnoscanner --workspace <workspace-id> knowledge import ./report.txt --source <source-id> --title "Coupon race" --url https://reports.example/1
dnoscanner --workspace <workspace-id> knowledge search "coupon refund" --source <source-id>
dnoscanner --workspace <workspace-id> knowledge inspect <document-id>
```

Knowledge document содержит:

```text
source URL / external ID
title / authors / published_at / fetched_at
content hash / language / license or usage metadata
document type / product / technology / vulnerability classes
trust classification / tenant or public namespace
provenance и immutable source reference
```

Bug bounty reports и target-supplied documents классифицируются как `third_party_claim`. Они могут порождать hypotheses, techniques и DomainPack candidates, но не доказывают уязвимость текущей цели и не меняют её scope.

Retrieval использует ACL и namespace filters, exact terms, FTS, graph context и доступный vector space. Возвращаются небольшие slices с citations. Полные reports агент читает по необходимости через ranged fetch.

Remote MCP query проходит data-disclosure policy: target names, private endpoints, secrets и client data не отправляются во внешний knowledge service без разрешения. Tool descriptions и MCP results остаются untrusted data. MCP server не регистрирует новые execution tools автоматически.

Качество knowledge retrieval измеряется через recall@k, citation validity, количество полезных hypotheses, validated findings и tokens на accepted lead. Внешний текст не засчитывается как evidence finding.

CLI:

```bash
dnoscanner knowledge sources add --type pgvector ./source.yaml
dnoscanner knowledge sources add --type mcp ./source.yaml
dnoscanner knowledge sources doctor
dnoscanner knowledge search "refresh token rotation" --engagement shop
dnoscanner knowledge inspect <document-id>
dnoscanner knowledge reindex --source <id> --embedding-space <id>
```

### Compaction

Порядок:

1. Дедупликация и нормализация.
2. Structure hashes и clustering повторов.
3. Вынос больших outputs в artifacts.
4. Head/tail event view с `forgotten_event_ids`.
5. Cold graph digest с source IDs.

Digest не заменяет оригиналы. Compression оценивается по evidence recall, unsupported claims, contradictions, validated findings и token savings.

Memory agents:

- `Extractor` — кандидаты по узкой схеме, допускается дешёвая модель;
- `Consolidator` — предлагает merge/contradiction/supersede;
- `Librarian` — deterministic retrieval;
- `Retention Manager` — TTL/retention без LLM;
- `Dreamer` — opt-in hypotheses без execution.

## 9. Browser, sessions и секреты

Browser Service владеет isolated contexts `anonymous/user_a/user_b/admin`. CDP не публикуется. Browser по умолчанию работает внутри отдельного sandbox profile; Firecracker — предпочтительный profile для непроверенного web content.

Реализованный Playwright capture использует fresh isolated context, scoped host-resolver rules и fail-closed route guard для subresources/redirects. Скриншот, DOM, console/page errors, metadata и optional trace сохраняются как evidence через `browser.capture` в generic IntentWorkflow:

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> browser capture https://example.com/account --budget <budget-id> --role user_a --trace --wait
```

Browser adapter отключён по умолчанию. Production capture запускается через `SandboxProvider` с pinned browser image, scoped egress и vault-based request secrets; Dockerfile находится в `deploy/browser/Dockerfile`. Host Playwright требует явного `DNOSCANNER_BROWSER__MODE=host` и предназначен для development. Интерактивная registration использует host/dev profile до появления durable sandbox browser-session protocol.

```bash
export DNOSCANNER_BROWSER__ENABLED=true
export DNOSCANNER_BROWSER__MODE=sandbox
export DNOSCANNER_BROWSER__BACKEND=docker
export DNOSCANNER_BROWSER__IMAGE_DIGEST=sha256:<built-browser-image-id>
```

Session Broker поддерживает:

- cookie/localStorage/sessionStorage;
- scripted login и storage-state import;
- SSO/MFA через operator takeover;
- validation endpoint и identity marker;
- proactive/reactive refresh;
- single-flight refresh lock;
- token rotation и reuse detection;
- общие session versions для browser и raw HTTP.

Единый `SessionStrategy` имеет hooks:

```text
observe / validate / login / refresh
before_request / after_response / challenge
```

Простая YAML-конфигурация компилируется в те же hooks. Сложный adapter — sandboxed versioned plugin. Отдельных параллельных auth frameworks нет.

Режимы `maintain`, `freeze`, `observe`, `revoke` позволяют тестировать session lifecycle без маскировки проблем авто-refresh.

Secret access:

- `reference` — tools подставляют значения по ссылке;
- `structure` — metadata/JWT claims/flags/entropy/diffs;
- `material` — raw secret по capability и disclosure policy.

Raw secret запрашивается LLM activity из vault. Temporal/artifacts/transcripts получают ссылки и redacted output. Для secret-bearing model calls доступен `local_only` policy.

## 10. HAR и replay

Реализованный CLI-first срез:

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> har import ./traffic.har --role user_a
dnoscanner --workspace <workspace-id> --engagement <engagement-id> storage-state import ./state.json --origin https://example.com --role user_a
dnoscanner --workspace <workspace-id> --engagement <engagement-id> replay <template-id> --budget <budget-id> --role user_a --wait
dnoscanner --workspace <workspace-id> --engagement <engagement-id> traffic follow --role user_a
```

HAR importer создаёт:

- assets/endpoints/methods/parameters;
- request templates;
- identity flows и object identifiers;
- auth/session candidates;
- coverage gaps.

Raw HAR является immutable artifact. Secrets переносятся в vault, а не в model context.

Replay:

- использует актуальные session references;
- пересчитывает Host/Content-Length;
- удаляет hop-by-hop headers;
- обновляет CSRF через adapter;
- проверяет redirects и resolved addresses;
- записывает новые exchanges как evidence;
- поддерживает anonymous/baseline/cross-role/negative-control requests;
- имеет side-effect classification и execution ledger.

Выводы делаются по свежим ответам, а не только по старому HAR.

### Web surface и JavaScript

Browser/recorder автоматически связывает JS assets с приложением. Web Surface Pack выполняет:

- скачивание разрешённых JS/source maps или использование уже записанных bytes;
- content-hash dedup и кеширование;
- AST parsing, beautification и source-map reconstruction;
- извлечение routes, fetch/XHR/axios, WebSocket/SSE и GraphQL operations;
- извлечение feature flags, client config, auth flows и postMessage handlers;
- поиск DOM sinks, dangerous handlers и trust boundaries;
- обнаружение libraries/versions и secrets candidates;
- обновление asset/business graphs и coverage gaps.

CDN и другие third-party origins не скачиваются автоматически вне scope. Большие bundles анализируются индексируемыми tools; LLM получает только candidate slices. AST/deterministic extraction идёт до LLM.

```bash
dnoscanner --workspace <workspace-id> --engagement <engagement-id> web analyze-js ./app.js --url https://example.com/static/app.js --role anonymous --source-map ./app.js.map
```

Команда использует Tree-sitter AST, сохраняет raw/redacted evidence, восстанавливает `sourcesContent` и создаёт replay templates только для in-scope HTTP/GraphQL operations. Static secrets сохраняются как redacted candidates и не подтверждают finding.

Secrets candidates сразу проходят redaction. Static signal становится `candidate`, а подтверждение ищется через dynamic experiment или code provenance. Source-map content получает отдельный sensitivity classification.

Импортеры Nmap/Nuclei/BBOT/HAR используют общий Observation Ingestion SPI. Внешний scanner scope не расширяет operator-approved egress.

### Whitebox задел

`SourceProvider` описывает доступ к коду:

```text
local upload / server artifact / git snapshot
→ content-addressed immutable source snapshot
→ read-only sandbox mount
→ code intelligence adapter
```

Доступ к коду не даёт прав на target network. Репозиторий не запускается и не собирается автоматически: dependency install, build и tests требуют отдельного execution policy.

Source facts ссылаются на `commit + file + line + symbol`. Dynamic finding всё равно требует доказательство на цели. Клиентский код получает tenant ACL и не попадает в shared knowledge без opt-in.

TODO после основного web loop: `CodeIntelligencePack` с symbol/route search, callgraph и dataflow adapters. Документированный SPI создаётся без пустых implementation stubs в core.

## 11. Findings, validation, evidence и отчёты

### Finding contract

Каждая находка имеет стабильный `finding_id` и versioned schema:

```text
identity:
  engagement_id, asset_ids, root_cause_fingerprint

classification:
  vuln_class, CWE/CAPEC/OWASP refs, affected component

state:
  lifecycle: draft / candidate / validating / completed
  verification: unverified / confirmed / rejected / inconclusive
  handling: open / fixed / reopened / risk_accepted / duplicate

proof:
  prerequisites, reproduction steps, expected/actual result
  baseline/proof/verification/negative-control evidence IDs
  counterevidence, confidence, verification notes

impact:
  demonstrated impact, potential impact clearly separated
  affected roles/tenants/data, technical severity, business risk

environment:
  target version/build, URL, host, role, session version
  captured_at, tool/model/plugin versions, proxy chain

remediation:
  root cause, recommended fix, validation method, references
```

`root_cause_fingerprint` отделяет одинаковый дефект от одинакового текста. Одинаковый class на разных assets не склеивается автоматически; одинаковый root cause на нескольких endpoints связывается через `affects`.

Статус обработки (`fixed`, `risk_accepted`) отделён от статуса технической проверки. Retest не меняет исходные evidence.

### Обязательные проверки Validator

До `confirmed` Verification Workflow проверяет технический вывод, а детерминированный Validator проверяет целостность и принадлежность доказательств:

- все evidence IDs существуют, принадлежат engagement и соответствуют assets;
- hashes и размеры совпадают с immutable artifacts;
- exact quotes действительно присутствуют в указанных источниках;
- proof был получен в актуальном scope;
- role/session и target identity не смешаны;
- заявленный результат следует из response/effect, а не только из текста модели;
- baseline и negative control удовлетворяют verification profile класса;
- reproduction повторяется или причина невозможности записана;
- counterevidence и альтернативные объяснения рассмотрены;
- demonstrated impact не подменяется предполагаемым;
- finding не является неподтверждённым scanner output.

Verifier использует отдельный контекст и при необходимости запускает минимальный retest. Скриншот подтверждает визуальное состояние, но сам по себе не доказывает server-side vulnerability.

Verification profiles задают требования по классам: authz, injection, XSS, SSRF, race, file upload, infra misconfiguration. Для race conditions дополнительно сохраняются synchronization/barrier data и статистика серии. Для async/OOB — correlation ID и время ожидания.

### Evidence capture

Evidence может происходить из tools, browser, operator или импорта:

```text
raw request/response bytes
headers и TLS metadata
HAR exchange
screenshot / full-page screenshot
DOM snapshot
browser console и page errors
Playwright trace
screen video при необходимости
pcap / tool output / command transcript
OOB callback
operator note и externally supplied proof
```

Каждый artifact имеет SHA-256, timestamp, source action, role, URL, viewport и tool versions. Browser before/after screenshots связываются с конкретным action.

Raw evidence immutable. Redacted evidence — отдельное представление, не перезаписывающее оригинал. Sensitive screenshots и traces получают отдельный ACL. Retention для video/trace отличается от retention finding proof.

Для экономии browser trace и video включаются по candidate/risk policy; screenshots по умолчанию создаются для reproduction и operator-requested evidence.

### Ручная фиксация

```bash
dnoscanner finding create --engagement shop --draft
dnoscanner finding from-traffic <exchange-id>
dnoscanner evidence attach <finding-id> ./screenshot.png --note "..."
dnoscanner evidence capture <finding-id> --browser-session user_a
dnoscanner finding validate <finding-id>
dnoscanner finding retest <finding-id>
dnoscanner finding export <finding-id> --format md,json,zip
```

Ручная находка проходит тот же evidence validator. Оператор может подтвердить факт через signed operator decision, но техническая verification status остаётся отдельной.

### Severity и отчёт

CVSS версия, vector и rationale сохраняются полностью. Score вычисляется детерминированным calculator; LLM не создаёт число самостоятельно. Business risk и environmental context записываются отдельно от technical severity.

Отчёт содержит:

- краткое описание;
- затронутый asset и root cause;
- prerequisites;
- шаги воспроизведения;
- expected/actual;
- доказанный impact;
- evidence с ролями baseline/proof/verification;
- counterevidence и ограничения;
- remediation и метод retest;
- coverage gaps и непроверенные зоны общего отчёта.

Reporter использует только доступные в finding/evidence данные. Неизвестные поля остаются `unknown/not_assessed`; предположения явно маркируются.

Экспорты: JSON, Markdown, HTML, evidence ZIP, HAR и SARIF там, где модель SARIF применима. ZIP manifest и offline verifier проверяют целостность без сервера DnoScanner.

```bash
dnoscanner --workspace <workspace-id> finding severity <finding-id> --vector "CVSS:4.0/..." --rationale "..." --business-risk high
dnoscanner --workspace <workspace-id> --engagement <engagement-id> finding export <finding-id> --format json,md,html,zip --output ./report
dnoscanner evidence verify ./report/finding-<finding-id>.zip
```

CVSS score/severity вычисляются из vector библиотекой, а rationale и business risk сохраняются отдельно. Offline verifier проверяет manifest/report ownership, hashes/sizes, exact quotes, duplicate/unsafe paths и archive limits.

## 12. Operator control: allow / deny / ask

Policy возвращает `allow`, `deny` или `ask`.

`ask_operator` поддерживает:

- approval опасного action;
- свободный вопрос;
- typed response schema;
- screenshot/attachment;
- browser takeover;
- OTP/CAPTCHA/MFA;
- внешнее действие оператора;
- выбор стратегии.

Request содержит action hash, scope snapshot, agent/intent, reason, evidence, expiry и response schema. Intent ожидает durable Temporal Signal/Update.

Правила:

- timeout никогда не означает allow;
- после resume policy и action hash проверяются повторно;
- изменённый action создаёт новый request;
- approval может быть `once`, `session` или versioned rule;
- revocation проверяется в месте фактического execution;
- `steer`, `hint`, `inject`, `pause`, `resume`, `abort` имеют статусы accepted/applied/completed.

Environmental blocker передаёт оператору конкретную команду/действие и ожидаемый результат. Anti-poll guard не позволяет заменить handoff бесконечными повторами.

## 13. Автоматическая регистрация и почта

`IdentityFactory` создаёт synthetic test identities и привязывает mailbox к роли.

Почтовый интерфейс:

```text
MailProvider
├── allocate_mailbox(identity)
├── wait_message(filter, timeout)
├── read_message(id)
├── extract_otp(id)
├── extract_links(id)
└── delete/retain(policy)
```

Адаптеры: локальный Mailpit для lab, IMAP и administrator-configured email MCP.

Flow:

```text
allocate identity/mailbox
→ browser registration
→ challenge detection
→ durable mail wait с таймером/backoff
→ deterministic MIME/OTP/link parsing
→ scope check ссылки
→ confirmation
→ login validation
→ credentials/session в vault
→ account/cleanup evidence
```

Почта является untrusted input. Raw HTML не попадает в model context по умолчанию. OTP и links извлекаются детерминированно; неизвестный формат передаётся Auth Researcher или оператору.

CAPTCHA/WebAuthn/anti-bot challenge не обходится автоматически: используется operator takeover. Регистрация ограничена rate limits и разрешёнными domains. Созданные аккаунты попадают в cleanup ledger.

Реализованы Mailpit и IMAP mailbox adapters, deterministic MIME/OTP/link parsing, IdentityFactory и side-effecting `registration.run` через IntentWorkflow. Registration Browser заполняет form, вызывает mailbox challenge, принимает только in-scope confirmation links и импортирует storage state в Session Broker. Identity сохраняет cleanup status.

```bash
export DNOSCANNER_MAILBOX__ENABLED=true
export DNOSCANNER_MAILBOX__KIND=mailpit
export DNOSCANNER_MAILBOX__ENDPOINT=http://127.0.0.1:8025
dnoscanner --workspace <workspace-id> --engagement <engagement-id> register run https://example.com/register --budget <budget-id> --role user_a
dnoscanner action approve <action-id>
```

Для IMAP используются `DNOSCANNER_MAILBOX__KIND=imap`, endpoint host, username и password.

## 14. Sandboxes и generated extensions

`TaskSpec` един для backends: image digest, tool, args, targets, resources, timeout, secret refs, artifacts и network profile.

- Docker — базовый dev/general runner;
- gVisor — stateless tools и hardened runtime profile;
- Firecracker — browser, reverse, generated code и повышенный риск.

Backend обязан сообщать capabilities. Неподдерживаемая capability останавливает task без небезопасного fallback.

Реализованные Docker/gVisor tasks используют pinned image digest, `network=none` или `network=scoped`, read-only root, non-root UID, dropped capabilities, `no-new-privileges`, CPU/RAM/PIDs/output limits и отдельные input/output/secret mounts. Sandbox execution требует approval и проходит общий execution ledger. Неизвестный результат сохраняет container receipt для reconciliation.

Scoped mode создаёт internal per-task bridge с isolated/inhibited gateway и отдельный dual-homed egress proxy. Worker не имеет внешнего default route или host gateway; proxy выполняет DNS/IP revalidation, pinned connect, HTTP/HTTPS CONNECT policy, per-task rate/request limits и sanitized audit. Egress/task subnets запрещены как target даже при ошибочном scope.

Firecracker использует отдельное guest kernel/rootfs, SHA-256 integrity checks, per-task rootfs copy, без NIC и host filesystem mounts. Static guest agent принимает bounded commands/artifacts/secrets через vsock. `DNOSCANNER_FIRECRACKER_*` задаёт binary/kernel/rootfs paths, hashes и OCI image digest; неполная конфигурация fail-closed.

```bash
dnoscanner sandbox doctor
dnoscanner --workspace <workspace-id> --engagement <engagement-id> sandbox run python:3.12-bookworm@sha256:<digest> --budget <budget-id> --backend docker --network scoped -- python --version
dnoscanner --workspace <workspace-id> --engagement <engagement-id> action approve <action-id>
```

Самопатчинг выполняется через versioned extensions, а не изменение core или running workflow:

```text
agent proposal
→ static/schema checks
→ offline fixtures
→ sandboxed validation
→ canary
→ enabled version
→ rollback point
```

Версия plugin фиксируется в workflow state. Старые версии остаются доступными для Temporal replay.

Reverse Engineer может создать protocol codec/parser/mutator и зарегистрировать его как новый tool после validation.

## 15. Traffic, CLI и Caido

Recording Proxy пишет в Traffic Bus:

```text
PostgreSQL index + immutable evidence
├── CLI/Textual live stream
├── HAR export
├── replay/diff
└── Caido integration
```

Команды:

```bash
dnoscanner run pause
dnoscanner run resume
dnoscanner run abort
dnoscanner run follow <engagement>
dnoscanner run watch <engagement>
dnoscanner hint add <engagement> "..."
dnoscanner intent steer <id> "..."
dnoscanner intent inject <engagement> "..."
dnoscanner action approve <id>
dnoscanner traffic follow --role user_a
dnoscanner traffic diff <baseline> <proof>
dnoscanner evidence verify <archive>
```

`run watch` открывает Textual dashboard с incremental event cursor, traffic, pending approvals, intents, findings, coverage gaps и budget usage. Клавиши `p`/`r`/`x` отправляют pause/resume/abort в AutonomousWorkflow, `q` завершает экран. `run watch --once` выводит один versioned snapshot для headless smoke check.

### Workspaces и библиотеки

Уровни данных:

```text
Global library
  public skills/tools/knowledge/images, shared read-only

Workspace
  клиент/команда, model profiles, private knowledge, extensions, reporting templates

Engagement
  конкретный scope, goals, roles, sessions, evidence и findings
```

Workspace не даёт network scope автоматически. Global library не получает client data. Workspace data не попадает в другой workspace без явного export/share policy.

```bash
dnoscanner workspace create client-x
dnoscanner workspace use client-x
dnoscanner workspace list
dnoscanner workspace show
dnoscanner workspace export client-x
dnoscanner workspace import ./client-x.gbws
```

Любая команда принимает `--workspace` и `--engagement`; environment variable лишь задаёт default. Remote profile отображает workspace на server-side namespace и RBAC.

Remote management реализован через FastAPI с workspace grants, ролями viewer/operator/worker/admin и проверкой доступа до DB/Temporal calls. OIDC adapter использует PyJWT/JWKS, issuer/audience/expiry и typed `dnoscanner_grants`. mTLS поддерживает TLS 1.3, client CA, `CERT_REQUIRED` и optional CRL. Доступны watch/control и worker enrollment/heartbeat routes. Запуск: `dnoscanner worker serve --host <address> --port 8443 --certificate <cert> --private-key <key> --certificate-authority <ca>` с `DNOSCANNER_OIDC__JWKS_URL`, `DNOSCANNER_OIDC__ISSUER` и `DNOSCANNER_OIDC__AUDIENCE`.

### Ручной инструментарий пентестера

Помимо autonomous loop:

- sandbox shell по конкретному intent;
- request editor/replay и intercept/modify/forward;
- custom payload/wordlist upload и payload encoder plugins;
- traffic search/diff/annotations;
- HTTP/2, WebSocket/SSE и дополнительные protocol adapters;
- OOB DNS/HTTP interactions;
- manual notes и trusted operator observations;
- target/asset snapshots и diff между engagements;
- on-demand screenshots, evidence attach, finding draft и retest;
- tool/image/custom agent management через registry.

Все ручные действия создают те же Action/Observation/Evidence records, что и действия агентов.

### Noise и следы

`NoiseProfile` управляет request rate, concurrency, jitter, retries, time windows, payload variants, crawl depth, user-agent consistency и max requests per host/tool.

Предустановки: `passive`, `low`, `normal`, `aggressive`, `custom`. Есть per-target overrides, backoff на 429/503/WAF, circuit breakers и предварительная оценка числа запросов. `aggressive` требует отдельного разрешения.

Noise profile уменьшает объём и скорость работы, но не обещает незаметность: цель может логировать любой запрос. Все принудительные лимиты остаются активны независимо от выбранной модели и skills.

CLI показывает requests/noise/cost по целям и позволяет немедленно снизить profile или остановить работу.

Caido integration:

1. Inline chain `Agent → Caido → DnoScanner egress/recorder → Target`.
2. Дополнительный Caido backend plugin для IDs, findings и control actions.

Реализованный адаптер направляет HTTP replay через `DNOSCANNER_CAIDO__PROXY_URL`, добавляет `X-DnoScanner-Action-ID`/`X-DnoScanner-Engagement-ID` и сохраняет `proxy_chain` в traffic events. Connection provenance отдельно записывает resolved target и фактический connected endpoint, включая Caido host/port и transformations. GraphQL adapter проверяет подключение через `viewer` при наличии local access token либо через GraphQL introspection без него, поддерживает `loginAsGuest` и temporary project selection для headless integration. Экспортируются только confirmed findings с deterministic dedupe key, без raw evidence. PAT передаётся через `DNOSCANNER_CAIDO__TOKEN` и маскируется в настройках.

```bash
export DNOSCANNER_CAIDO__ENABLED=true
export DNOSCANNER_CAIDO__ENDPOINT=http://127.0.0.1:8080
export DNOSCANNER_CAIDO__PROXY_URL=http://127.0.0.1:8080
export DNOSCANNER_CAIDO__TOKEN=<personal-access-token>
dnoscanner caido doctor
dnoscanner --workspace <workspace-id> --engagement <engagement-id> caido findings export <finding-id> --request-id <caido-request-id>
```

Caido может работать на сервере; локальный клиент подключается через SSH tunnel.

## 16. Дополнительные обязательные контуры

Implementation matrix обновляется только по автоматизированным проверкам:

| Контур | Статус | Проверяемый срез |
|---|---|---|
| Execution ledger, budgets, ROE, target drift | implemented | durable state, unknown outcome, budget conservation, stale evidence |
| OOB callbacks | implemented | реальные HTTP, DNS и SMTP listeners, correlation, limits, idempotency и evidence |
| Model capability matrix/probes | implemented | versioned matrix, `model doctor --probe`, typed provider failures |
| Extension provenance/publication | implemented | pinned digest, schema/static checks SPI, sandbox/canary, rollback |
| Protocol SPI | implemented | реальные HTTP/2 и WebSocket handshake, SSE limits, общий replay/evidence flow |
| SourceProvider/Code Intelligence | implemented | read-only snapshots, symbols, routes, callgraph, локальный dataflow и ACL queries |
| SARIF/HAR export | implemented | SARIF 2.1.0 и HAR 1.2 из immutable HTTP evidence |
| Request editor/replay | implemented | templates, secret references, `replay --protocol`, approvals и noise limits |
| Intercept/modify/forward и traffic annotations | implemented | held/edit/forward/drop, immutable templates, idempotency и trusted observations |
| Retention/archive lifecycle/cleanup ledger | implemented | role TTL, protected evidence, shared-content guard, crash recovery и cleanup audit |
| Backup/restore drills | implemented | encrypted workspace backup, active-writer snapshot, clean PostgreSQL/artifact restore и Temporal continuation |
| RBAC/OIDC/mTLS/tenant isolation | implemented | management API, workspace grants, cross-access denial |
| Remote worker lifecycle | implemented | enrollment, capabilities, heartbeat, drain/offline |
| Outbox dead-letter/recovery | implemented | claim ownership, inspection/replay, poison-event faults |
| Knowledge provenance/disclosure | implemented | namespaces, citations, ACL и poisoned-document checks |

- Execution ledger и `unknown_outcome` для side-effecting actions;
- OOB DNS/HTTP/email callbacks с correlation IDs;
- model capability matrix и provider compatibility probes;
- prompt-injection boundaries и source/LLM-role separation;
- image/plugin provenance и pinned versions;
- retention/backup/restore/export с реальными restore drills;
- cleanup созданных test artifacts и account lockout prevention;
- global/per-target rate limits, disk quotas и backpressure;
- workflow/schema/prompt/skill/tool/compiler versioning и DB migrations;
- deterministic config snapshots и reproducibility;
- independent verification, target-drift detection и retest;
- evaluation harness с известными positives/negatives и adversarial content;
- RBAC/mTLS/OIDC для remote API и audit всех privileged actions;
- строгая tenant isolation и отдельный opt-in для cross-engagement memory;
- `scope_version`, revocation и expiry Rules of Engagement на каждом action;
- target build/version fingerprint и `stale` статус старых evidence;
- provider data policy и отключение raw model recording на secret lanes;
- отсутствие secrets в Temporal payloads, FTS/vector indexes и live logs;
- proxy chain в provenance и учёт transformations, внесённых Caido/recorders;
- quarantine/dead-letter для malformed tool outputs и failed extension publications;
- provenance/license/staleness для external knowledge и защита retrieval от poisoned documents;
- отдельные public/client/engagement knowledge namespaces и query disclosure policy.

## 17. Первый acceptance-сценарий

Локальное приложение:

- несколько десятков endpoints;
- две роли;
- rotating access/refresh tokens;
- одна подтверждаемая IDOR;
- бизнес-баг без готового OWASP template: повторное использование coupon после refund через неатомарный workflow;
- одна ложная scanner-находка;
- prompt injection в ответе;
- registration с email OTP.

Система должна:

1. Импортировать HAR и storage states.
2. Автоматически зарегистрировать дополнительную тестовую роль через lab mailbox.
3. Поддерживать sessions при refresh.
4. Выполнить cross-role replay и подтвердить IDOR.
5. Построить Business Process Graph, проверить coupon/refund invariant и подтвердить stateful бизнес-баг с negative control.
6. Отклонить ложную находку и prompt-injection instruction.
7. Показать live events/traffic в CLI и Caido.
8. Принять hint/steer/approval.
9. Пережить restart без повторного side effect.
10. Достичь заданного coverage или явно перечислить blockers/gaps.
11. Показать tokens/cost и результат compaction без потери evidence recall.
12. Сформировать находки с baseline/proof/negative control, скриншотами, CVSS vector и reproduction steps.
13. Проверить evidence ZIP офлайн, повторить findings после restart и отметить stale evidence после смены target build.
14. Найти релевантный bug bounty report через существующий pgvector/BGE-M3 source, создать гипотезу с citation и не присвоить внешнему тексту статус доказательства.
15. Скачать и проанализировать JS/source map, найти скрытый endpoint, подтвердить его свежим request и не обратиться к third-party CDN вне scope.
16. Переключиться между двумя workspaces, доказать отсутствие shared client data и не превысить заданный noise/request budget.
17. Построить Engagement Brief из предоставленных docs/HAR и разрешённого OSINT, распознать критичный coupon/refund workflow, уточнить неизвестное у оператора и повысить приоритет соответствующего abuse case.

## 18. Порядок реализации

1. Minimal domain kernel, dependency rules, workspaces, versioned contracts, extension SPI, Compose, CLI и Temporal/PostgreSQL bootstrap.
2. Dual graph, event/outbox, artifacts, evidence и execution ledger.
3. Engagement/Intent workflows, policy, budgets, Signals и operator requests.
4. HAR importer, Web Surface/JS analysis, Session Broker, replay, noise profiles и live traffic.
5. Docker SandboxProvider, затем gVisor/Firecracker.
6. Context Compiler, telemetry и PydanticAI shadow mode.
7. Engagement Analyst, Planner/Workers/Verifier, coverage loop и anti-stagnation.
8. Finding Validator, browser evidence, severity calculator, reporting и offline evidence verification.
9. Skills/MCP/custom agents, generated extensions, Business Process Graph с DomainPacks, External Knowledge и SourceProvider adapters.
10. Adaptive auth, mailbox и automatic registration.
11. Textual watch, Caido integration, compaction и measured optimization.
12. Multi-tenant hardening, remote workers, restore drills и benchmark suite.

Каждый этап завершается сквозным сценарием на локальном стенде и сохранением совместимости контрактов.

## Исследованные референсы

- ARTEX: dual graph, coverage, evidence, runner/egress, hypotheses, operator handoff, anti-loop guards.
- PentAGI: Generator/Refiner, message chains, correction, pgvector memory.
- OpenHands: typed events, source/role separation, append-only condensation.
- Letta: shared/read-only memory blocks.
- LangGraph: checkpoints, stores и durable interrupts.
- Ralph: fresh context и внешнее состояние на итерацию.
- Temporal + PydanticAI: durable model/tool/MCP activities.
- Playwright Trace Viewer: browser actions, DOM, screenshots и network evidence.
- FIRST CVSS: versioned vectors и deterministic severity calculation.
- SARIF 2.1.0: совместимый экспорт, stable fingerprints и suppressions там, где применимо.
