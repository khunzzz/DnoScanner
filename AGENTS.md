# AGENTS.md

## Проект

DnoScanner — Python 3.12 CLI для авторизованного исследования в заданном scope. Основные зависимости: PostgreSQL, Temporal, Pydantic, Click и PydanticAI.

Пользовательская документация начинается с `README.md`, устройство кода описано в `ARCHITECTURE.md`, команды разработки — в `docs/development.md`.

## Команды

```bash
uv sync --extra dev --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -q
uv lock --check
```

Для integration-тестов запустите `docker compose up -d postgres`. Тесты Docker, gVisor, Firecracker, browser и Caido требуют соответствующего окружения; не скрывайте сбой под skip.

## Архитектура

- `domain/` — чистые инварианты и state machines без I/O и infrastructure imports.
- `application/` — сценарии и транзакционные границы через порты.
- `ports/` и `contracts/` — интерфейсы и версионируемые DTO.
- `infrastructure/` — PostgreSQL, Temporal, HTTP, browser, sandbox и остальные adapters.
- `composition.py` — ручная сборка зависимостей.
- `cli_commands/` — тонкий Click-слой без бизнес-правил.

Сохраняйте направление зависимостей `domain ← application ← infrastructure`. Архитектурные ограничения проверяются в `tests/test_architecture.py`.

## Обязательные инварианты

- Активные действия проверяют scope, policy и budget непосредственно перед выполнением.
- Approval привязан к action hash; timeout и unavailable policy означают deny.
- Side effects проходят execution ledger. При `unknown_outcome` нужен reconciliation, а не слепой retry.
- Secrets передаются по references и не попадают в events, logs, Temporal payloads или model context.
- Raw evidence immutable; redacted evidence хранится отдельно.
- Вывод LLM остаётся proposal до детерминированной проверки evidence.

## Изменения

- Следуйте существующим типам, именам и структуре соседних модулей.
- Добавляйте тесты для изменений поведения, используя текущие fixtures и маркеры.
- Не добавляйте зависимости без необходимости; сначала проверьте `pyproject.toml` и `uv.lock`.
- Не исправляйте несвязанные ошибки и не меняйте чужие файлы.
- Обновляйте документацию вместе с поведением: CLI — `docs/cli.md` и `docs/guide.md`, настройки — `docs/configuration.md`, границы компонентов — `ARCHITECTURE.md`.
- Проверяйте пользовательские примеры реальными командами, когда это возможно.
- Перед завершением проверьте `git status` и удалите созданные проверками временные файлы.

Активные сетевые проверки выполняйте только против локальной лаборатории или целей, явно разрешённых пользователем.
