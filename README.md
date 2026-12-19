# DnoScanner

DnoScanner — CLI для авторизованного исследования веб-приложений и инфраструктуры. Он повторяет запросы в заданном scope, управляет автономными агентами и сохраняет доказательства для независимой проверки.

Python 3.12, PostgreSQL и Temporal. LLM подключается опционально.

> Активные проверки разрешены только на системах, тестировать которые вам разрешено.

## Возможности

- HAR, storage state, HTTP replay, HTTP/2, WebSocket, SSE и ручное изменение запросов.
- Анализ JavaScript, source maps и Python-кода.
- Playwright, Docker, gVisor и Firecracker с ограничениями сети и ресурсов.
- Автономное планирование, бюджеты, approvals и управление выполнением.
- Workspace tool manifests, immutable tools.lock, TargetProfile и sandboxed generic execution.
- Immutable evidence, CVSS, отчёты и офлайн-проверка ZIP.
- Backup/restore, OpenTelemetry, OIDC и mTLS.

## Быстрый старт

Нужны Python 3.12, [uv](https://docs.astral.sh/uv/) и Docker с Compose.

```bash
uv sync --locked
docker compose up -d postgres
uv run dnoscanner doctor
```

Создайте `engagement.json` для своей лаборатории:

```json
{
  "engagement": "local-lab",
  "authorization_confirmed": true,
  "web_targets": ["http://127.0.0.1:8080"],
  "allowed_cidrs": ["127.0.0.0/8"]
}
```

Создайте рабочий контекст и бюджет:

```bash
WORKSPACE_ID="$(uv run dnoscanner workspace create local-lab)"
ENGAGEMENT_ID="$(uv run dnoscanner --workspace "$WORKSPACE_ID" engagement create ./engagement.json)"

export DNOSCANNER_WORKSPACE="$WORKSPACE_ID"
export DNOSCANNER_ENGAGEMENT="$ENGAGEMENT_ID"

uv run dnoscanner engagement start
uv run dnoscanner budget create --requests 20
uv run dnoscanner run watch --once
```

Импорт HAR не отправляет запросы в цель:

```bash
uv run dnoscanner har import ./traffic.har --role user_a
```

Для replay, browser, sandbox и autonomous mode дополнительно нужны Temporal CLI и `uv run dnoscanner worker run`. Полный пример — в [руководстве по первому запуску](docs/getting-started.md).

## Документация

- [Первый запуск](docs/getting-started.md)
- [Практические сценарии](docs/guide.md)
- [Команды CLI](docs/cli.md)
- [Настройка](docs/configuration.md)
- [Архитектура](ARCHITECTURE.md)
- [Эксплуатация](docs/operations.md) и [production-readiness](docs/production-readiness.md)
- [Разработка](docs/development.md)

Версия проекта — `0.1.0`. Статус проверок и границы готовности описаны в [production-readiness](docs/production-readiness.md).
