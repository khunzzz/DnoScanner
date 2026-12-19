# Production-readiness checklist

Этот checklist отделяет автоматические проверки кода от готовности конкретного развёртывания. Успешный локальный запуск сам по себе не подтверждает production readiness: нужно повторить проверки на release commit и в целевом окружении.

## 1. Статические проверки

На чистом checkout:

```bash
uv sync --extra dev --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv audit --locked
uv lock --check
```

## 2. Тесты

Базовый набор:

```bash
uv run pytest -m 'not integration and not benchmark' --cov --cov-report=xml
```

PostgreSQL, Temporal и protocol integration:

```bash
docker compose up -d postgres
uv run pytest -m 'integration and not docker and not gvisor and not firecracker and not browser and not caido'
```

Benchmarks:

```bash
uv run pytest -m benchmark --benchmark-json=benchmark.json
```

Для включённых deployment capabilities дополнительно запустите соответствующие Docker, gVisor, Firecracker, browser и Caido тесты. Команды и requirements приведены в [development](development.md).

В release notes фиксируйте фактический результат на конкретном commit, а не переносите старое число passed/skipped из документации.

## 3. Release gates

- [ ] GitHub Actions `static`, `unit`, `benchmark` и `integration` проходят на release commit из чистого checkout.
- [ ] Capability jobs проходят для всех функций, которые будут включены в deployment.
- [ ] Lockfile installation и dependency audit проходят на release commit.
- [ ] PostgreSQL, browser, sandbox и extension images закреплены digestами.
- [ ] Проверен offline evidence export и verification хотя бы одного release fixture.

## 4. Инфраструктура

- [ ] Database, artifacts, vault и backup keys находятся на постоянных раздельных хранилищах с отдельными access policies.
- [ ] Database network и management API доступны только intended clients.
- [ ] Temporal namespace и task queues соответствуют worker configuration.
- [ ] Production browser использует sandbox profile; host browser mode выключен.
- [ ] Sandbox backends сообщают необходимые capabilities через `sandbox doctor`.
- [ ] Настроены disk quotas, request budgets, noise profiles и retention rules.
- [ ] OpenTelemetry collector принимает metrics; payload secrets отсутствуют в telemetry.

## 5. Identity и remote access

- [ ] OIDC issuer, audience и JWKS проверены с реальными tokens.
- [ ] mTLS certificate chain, client CA и CRL применяются там, где требуется deployment policy.
- [ ] Workspace grants и роли viewer/operator/worker/admin проверены на allow и deny сценарии.
- [ ] Remote worker enrollment, heartbeat, drain и offline recovery проверены.
- [ ] Expired/revoked credentials и cross-workspace access отклоняются.

## 6. Model providers и внешние данные

- [ ] Для каждого включённого provider пройден `model doctor --probe`.
- [ ] Provider data policy утверждает, какие target data можно отправлять наружу.
- [ ] `DNOSCANNER_AGENTS__ALLOW_TARGET_DATA=true` включён только там, где передача разрешена.
- [ ] External Knowledge sources имеют namespace, provenance и disclosure policy.
- [ ] Secrets не попадают в logs, model context, Temporal payloads и search indexes.

## 7. Backup и recovery

- [ ] Encrypted workspace backup создан и проверен отдельным key.
- [ ] Clean-environment restore пройден с фактической deployment configuration.
- [ ] Vault master key восстанавливается через отдельную key-management процедуру.
- [ ] Temporal continuation после restore не повторяет завершённый side effect.
- [ ] Retention drill подтверждает защиту proof evidence и shared-content references.
- [ ] Операторы знают процедуру `unknown_outcome` reconciliation.

Основные сценарии приведены в [operational runbook](operations.md).

## 8. Готовность операторов

- [ ] Операторы имеют доступ к [первому запуску](getting-started.md), [CLI reference](cli.md) и [runbook](operations.md).
- [ ] Pause/resume/abort и approval/deny проверены на тестовом engagement.
- [ ] Outbox dead-letter inspection и retry проверены на контролируемом сбое.
- [ ] Security incident procedure включает session revocation, provider/extension disablement и evidence preservation.

## 9. Проверенные контуры реализации

Component и integration tests покрывают:

- execution ledger, budgets, scope revalidation и `unknown_outcome`;
- template-aware Action Catalog и отклонение unknown model references;
- immutable workspace tool locks, pinned generic sandbox execution и bounded scanner parsers;
- versioned TargetProfile projection;
- autonomous finding verification, goal proofs и Temporal recovery;
- redacted bounded evidence для concrete verifier;
- OOB HTTP, DNS и SMTP interactions;
- model capability probes и typed provider failures;
- extension provenance, sandboxed checks, canary и rollback;
- HTTP/2, WebSocket и SSE replay;
- SourceProvider и Python code intelligence;
- SARIF/HAR exports и offline evidence verification;
- request editing, intercept/modify/forward и traffic annotations;
- retention, cleanup ledger, encrypted backup и restore;
- RBAC/OIDC/mTLS и workspace isolation;
- remote worker lifecycle;
- outbox dead-letter/recovery;
- Knowledge provenance и disclosure controls.

Полный сквозной продуктовый acceptance — с двумя ролями, rotating sessions, IDOR, stateful business-logic bug, email OTP registration, prompt injection, Caido, restart recovery, workspace isolation и проверкой coverage — остаётся отдельным критерием. На текущий момент он не отмечен как завершённый.
