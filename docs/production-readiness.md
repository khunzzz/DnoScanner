# Production-readiness checklist

## Automated local gates

The current checkout passes:

- Ruff lint and format checks for production and tests.
- Strict mypy with Pydantic plugin.
- `uv audit --locked` with no known vulnerabilities.
- Full local suite: 259 passed, 3 capability-gated skips.
- Real PostgreSQL isolated databases and Temporal workflows.
- Real HTTP/2, WebSocket, DNS and SMTP exchanges.
- Encrypted backup, clean-environment restore and Temporal continuation without repeated side effect.
- Docker/Chromium/Caido integration only when their capabilities are explicitly available.

Reproduce the static gates:

```bash
uv sync --extra dev --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv audit --locked
uv run pytest -q
```

Run isolated gates independently:

```bash
uv run pytest -m 'not integration and not benchmark' --cov --cov-report=xml
uv run pytest -m benchmark --benchmark-json=benchmark.json
uv run pytest -m 'integration and not docker and not gvisor and not firecracker and not browser and not caido'
```

## Release gates

- [ ] GitHub Actions `static`, `unit`, `benchmark` and `integration` jobs pass on the release commit from a clean checkout.
- [ ] Required Docker, browser, Firecracker and Caido capability jobs pass on suitable runners for the enabled deployment features.
- [ ] Dependency audit and lockfile installation pass on the release commit.
- [ ] Deployment uses pinned PostgreSQL/browser/sandbox images and explicit extension digests.
- [ ] Production browser execution uses the sandbox profile; host browser mode is disabled.
- [ ] TLS, OIDC issuer/audience/JWKS and worker mTLS settings are configured and verified.
- [ ] Database, artifacts, vault and backup keys are on separate persistent storage and access policies.
- [ ] Backup verification and clean-environment restore drill pass with the actual deployment configuration.
- [ ] Model provider compatibility probe and data policy are approved for every enabled provider.
- [ ] Retention rules, disk quotas, request budgets and noise profiles are explicitly configured.
- [ ] Operators can access `docs/operations.md`, outbox dead-letter inspection and incident controls.

## Verified implementation contours

The implementation matrix in `ARCHITECTURE.md` tracks the evidence-backed status. The implemented contours include execution ledger and unknown outcomes, scope/budget enforcement, target drift, provider probes, extension rollback, protocol SPI, manual intercept/annotations, tenant/RBAC controls, remote worker lifecycle, retention ledger, SARIF/HAR and encrypted backup/restore.

The 17-step product acceptance scenario from section 17 is intentionally excluded from the current requested scope and is not marked as completed by this checklist.
