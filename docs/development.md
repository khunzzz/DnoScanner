# Разработка

## Подготовка

Нужны Python 3.12 и [uv](https://docs.astral.sh/uv/). Из корня репозитория:

```bash
uv sync --extra dev --locked
uv run dnoscanner doctor
```

Dev-зависимости включают pytest, Hypothesis, Ruff, mypy, coverage, pytest-benchmark и pyinstrument.

## Основные проверки

Перед отправкой изменения запустите:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -q
uv lock --check
```

Dependency audit, используемый в CI:

```bash
uv audit --locked
```

Форматирование выполняется отдельно:

```bash
uv run ruff format .
uv run ruff check --fix .
```

Не используйте автоматические исправления для несвязанных файлов: diff должен относиться к текущей задаче.

## Тесты без внешней инфраструктуры

```bash
uv run pytest -m 'not integration and not benchmark'
```

С coverage:

```bash
uv run pytest -m 'not integration and not benchmark' \
  --cov \
  --cov-report=term-missing
```

Минимальный coverage threshold задаётся в `pyproject.toml`.

## PostgreSQL и Temporal integration

Запустите PostgreSQL:

```bash
docker compose up -d postgres
```

Затем:

```bash
uv run pytest -m 'integration and not docker and not gvisor and not firecracker and not browser and not caido'
```

Тесты создают изолированные databases с уникальными именами и удаляют их после завершения. Основной DSN можно заменить:

```bash
export DNOSCANNER_TEST_DATABASE_DSN='postgresql://USER:PASSWORD@HOST:PORT/DATABASE'
```

Temporal test server скачивается тестовыми fixtures при необходимости. Каталоги `.tmp/temporal-test-server` и `.tmp/temporal-dev-server` создаются автоматически.

## Capability-gated тесты

Метки объявлены в `pyproject.toml`:

| Маркер | Требование | Команда |
|---|---|---|
| `docker` | Docker и необходимые images | `uv run pytest -m 'docker and not gvisor'` |
| `gvisor` | `runsc` | `uv run pytest -m gvisor` |
| `firecracker` | Подготовленный KVM/Firecracker host | `uv run pytest -m firecracker` |
| `browser` | Playwright Chromium | `uv run playwright install --with-deps chromium && uv run pytest -m browser` |
| `caido` | Официальный Caido CLI | `uv run pytest -m caido` |
| `postgres` | PostgreSQL | `uv run pytest -m postgres` |
| `temporal` | Temporal test server | `uv run pytest -m temporal` |

Отсутствие необязательной capability должно приводить к явному skip. Не отключайте тест только потому, что окружение настроено сложнее: сначала проверьте requirements маркера и CI workflow.

Для browser sandbox image собирается так:

```bash
docker build --file deploy/browser/Dockerfile deploy/browser
```

Для Caido путь к binary задаётся через `DNOSCANNER_CAIDO_TEST_BINARY`. Firecracker test root — через `DNOSCANNER_FIRECRACKER_TEST_ROOT`.

## Benchmarks

```bash
uv run pytest -m benchmark --benchmark-json=benchmark.json
```

Для отдельного сохранённого context доступны CLI-команды:

```bash
uv run dnoscanner eval compact ./context.json --output ./compact.json
uv run dnoscanner eval benchmark ./context.json --iterations 100 --output ./benchmark.json
uv run dnoscanner eval profile ./context.json --iterations 100 --output ./profile.txt
```

Benchmark results и profiling output являются артефактами запуска. Не добавляйте их в коммит, если изменение не требует обновить существующий baseline.

## Структура изменений

Сначала найдите ближайший вертикальный срез:

```text
domain invariant
  → application use case
  → port contract (если нужен внешний adapter)
  → infrastructure implementation
  → composition root
  → CLI command
  → tests and docs
```

Правила:

- Domain не выполняет DNS, filesystem, network, database или wall clock I/O.
- Application не импортирует concrete infrastructure adapters.
- Side effects проходят execution ledger и budget reservation.
- Boundary schemas версионируются; несовместимое изменение оформляется новой schema version.
- Secrets передаются по references, а не через events, logs и model context.
- Новые абстракции появляются вместе с реальным сценарием, без пустых SPI stubs.

Подробнее — в [архитектуре](../ARCHITECTURE.md).

## Документация

При изменении команды проверьте её через `--help`, выполните реальный пример там, где это возможно, и обновите:

- `docs/guide.md` — практический сценарий;
- `docs/cli.md` — синтаксис и зависимости;
- `docs/configuration.md` — новые переменные и поля;
- `README.md` — если изменился первый пользовательский путь.

При изменении потока execution, хранения или security boundary обновите `ARCHITECTURE.md`. Не переносите туда пошаговые CLI-инструкции: для них есть пользовательские документы.

## CI

GitHub Actions workflow `.github/workflows/quality.yml` запускает:

- `static`: Ruff, mypy и dependency audit;
- `unit`: тесты без integration/benchmark и coverage;
- `benchmark`: measured performance tests;
- `integration`: PostgreSQL/Temporal и доступные protocol tests;
- опциональные Docker, browser, Firecracker и Caido jobs на подходящих runners.

Перед release используйте [production-readiness checklist](production-readiness.md).
