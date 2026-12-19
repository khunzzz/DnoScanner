---
name: dnoscanner-cli
description: "Operate the repository's DnoScanner CLI for authorized assessments: setup, engagement context, HAR import, replay, Temporal workers, monitoring, autonomous runs, approvals, findings, and troubleshooting."
type: prompt
whenToUse: "When the user asks to install, run, monitor, configure, or troubleshoot DnoScanner; create an engagement; import traffic; replay requests; use autonomous or FreeHand mode; inspect logs; or export findings."
disableModelInvocation: false
---

# DnoScanner CLI

Выполни запрос пользователя через реальный CLI из корня репозитория. Используй `uv run dnoscanner ...`. Сначала определи требуемый результат и минимально необходимый сценарий.

## Обязательные правила

- Активные действия выполняй только против локальной лаборатории или целей, которые пользователь явно разрешил тестировать.
- При неизвестных цели, scope или полномочиях остановись до активного выполнения и уточни их.
- Не расширяй scope ради обхода deny, redirect или DNS/IP revalidation.
- Не придумывай команды и идентификаторы. Проверяй синтаксис через `uv run dnoscanner --help` и `uv run dnoscanner COMMAND --help`.
- Не печатай API keys, tokens, cookies, DSN и содержимое vault. Используй UUID и secret references.
- Не считай exit code доказательством результата. Проверь итог через `run watch`, `traffic`, JSON-ответ или `evidence verify`.
- При `unknown_outcome` останови повторы и следуй reconciliation-процедуре. Client timeout не показывает, произошёл ли side effect.
- Долгие Temporal server и worker запускай как отдельные фоновые процессы и останови их после завершения, если они были запущены для текущей задачи.

## Документация

Читай только нужный раздел, вместо копирования всей документации в инструкции:

- Первый запуск: `${KIMI_SKILL_DIR}/../../../docs/getting-started.md`
- Практические сценарии: `${KIMI_SKILL_DIR}/../../../docs/guide.md`
- Справочник CLI: `${KIMI_SKILL_DIR}/../../../docs/cli.md`
- Настройки: `${KIMI_SKILL_DIR}/../../../docs/configuration.md`
- Инциденты и `unknown_outcome`: `${KIMI_SKILL_DIR}/../../../docs/operations.md`

## 1. Выбери режим

| Задача | Зависимости |
|---|---|
| `doctor`, `evidence verify`, `eval` | Локальные файлы и Python environment |
| Workspace, engagement, HAR/JS import, traffic queries, `run watch --once` | PostgreSQL |
| `replay`, `browser capture`, `sandbox run`, `run once/auto`, approvals | PostgreSQL, Temporal и worker |
| `brief run`, planning, autonomous mode, FreeHand | Настроенный agent provider |
| Browser или registration | Включённый browser, а для registration ещё mailbox |

Не запускай Temporal, Docker sandbox или LLM, если задачу можно выполнить read-only командами.

## 2. Выполни preflight

```bash
uv sync --locked
docker compose up -d postgres
docker compose ps postgres
uv run dnoscanner doctor
```

Дождись `healthy` у PostgreSQL. Если проект уже настроен иначе, сохрани существующие `DNOSCANNER_DATABASE__DSN`, `DNOSCANNER_ARTIFACT_ROOT` и `DNOSCANNER_VAULT_ROOT`.

## 3. Установи контекст

Сначала проверь существующие UUID:

```bash
printf 'workspace=%s\nengagement=%s\n' \
  "${DNOSCANNER_WORKSPACE:-}" \
  "${DNOSCANNER_ENGAGEMENT:-}"
```

Для существующего engagement используй UUID пользователя или предыдущего вывода. Не создавай дубликат только потому, что переменные пусты.

Для нового engagement потребуй точные origins, TCP targets, CIDRs и подтверждение полномочий. Создай JSON по примеру из `docs/getting-started.md`. Поле `authorization_confirmed: true` устанавливай только при явном разрешении пользователя.

```bash
WORKSPACE_ID="$(uv run dnoscanner workspace create NAME)"
ENGAGEMENT_ID="$(uv run dnoscanner \
  --workspace "$WORKSPACE_ID" \
  engagement create ./engagement.json)"

export DNOSCANNER_WORKSPACE="$WORKSPACE_ID"
export DNOSCANNER_ENGAGEMENT="$ENGAGEMENT_ID"

uv run dnoscanner engagement start
BUDGET_ID="$(uv run dnoscanner budget create --requests 20)"
```

В новых терминалах экспортируй оба UUID повторно. Глобальные options ставятся перед командой:

```bash
uv run dnoscanner \
  --workspace "$WORKSPACE_ID" \
  --engagement "$ENGAGEMENT_ID" \
  run watch --once
```

У CLI нет команд `workspace list` или `workspace use`; не выдумывай их для восстановления контекста.

## 4. Импортируй исходные данные

HAR import сохраняет evidence и request templates, но не отправляет запросы:

```bash
uv run dnoscanner har import ./traffic.har --role user_a
```

Для получения template ID используй JSON до названия команды:

```bash
TEMPLATE_ID="$(uv run dnoscanner --json har import ./traffic.har --role user_a \
  | uv run python -c 'import json, sys; print(json.load(sys.stdin)["receipt"]["request_template_ids"][0])')"
```

Проверь `imported_entries`, `out_of_scope_entries` и `duplicate`. Не выбирай шаблон случайным образом, если их несколько.

Storage state и JavaScript подключай только при необходимости:

```bash
uv run dnoscanner storage-state import ./state.json \
  --origin https://example.com \
  --role user_a

uv run dnoscanner web analyze-js ./app.js \
  --url https://example.com/static/app.js \
  --role anonymous
```

Origins должны входить в scope текущего engagement.

## 5. Запусти active workflow

Для replay и других active workflows нужны Temporal CLI и worker.

В отдельном процессе:

```bash
mkdir -p .tmp
temporal server start-dev --db-filename .tmp/temporal.db
```

В другом процессе с теми же `DNOSCANNER_WORKSPACE`, `DNOSCANNER_ENGAGEMENT` и Temporal settings:

```bash
uv run dnoscanner worker run
```

Затем:

```bash
uv run dnoscanner replay "$TEMPLATE_ID" \
  --budget "$BUDGET_ID" \
  --role user_a \
  --mode baseline \
  --noise-profile low \
  --wait
```

Сохрани `workflow_id` и `action_id`. Без `--wait` выполнение продолжается в worker. Для повторяемой automation передавай стабильный `--idempotency-key`.

## 6. Наблюдай и управляй

```bash
uv run dnoscanner run watch --once
uv run dnoscanner run watch
uv run dnoscanner traffic list
uv run dnoscanner traffic follow
uv run dnoscanner traffic show EXCHANGE_ID
uv run dnoscanner outbox dead --limit 100
```

`run watch --once` возвращает события, active intents, pending approvals, budgets, findings и coverage gaps. Сохрани `cursor` и используй `--after CURSOR` для следующего среза.

В интерактивном dashboard: `p` — pause, `r` — resume, `x` — abort, `q` — выход. Стек-трейсы activities и executors ищи в выводе `worker run`.

Для pause/resume/abort:

```bash
uv run dnoscanner run pause
uv run dnoscanner run resume
uv run dnoscanner run abort
```

## 7. Используй autonomous mode осмотрительно

```bash
uv run dnoscanner model doctor
uv run dnoscanner brief run
uv run dnoscanner plan round --shadow
```

`model doctor --probe` делает реальный provider request. Для удалённого провайдера нужны настроенный API key и явно утверждённая передача target data.

После успешного shadow round:

```bash
uv run dnoscanner run once --budget "$BUDGET_ID"

uv run dnoscanner run auto \
  --budget "$BUDGET_ID" \
  --interval 5 \
  --max-rounds 100
```

Planner вызывается при изменении state hash. Принимается максимум четыре intents за раунд. В `run auto` дочерние workflows выполняются параллельно; в `run once` — последовательно. После каждого раунда проверяй новые evidence, расход бюджета и причину completion.

## 8. Обрабатывай approvals

Найди pending approvals через `run watch --once`. Перед решением сверь action ID, target, side effect, scope и бюджет.

```bash
uv run dnoscanner action approve ACTION_ID
uv run dnoscanner action deny ACTION_ID
```

Не подтверждай действие только ради продолжения workflow. Если назначение или риск неясны, запроси решение пользователя.

## 9. Проверь результат

```bash
uv run dnoscanner finding export FINDING_ID \
  --format json,md,html,zip \
  --output ./report

uv run dnoscanner evidence verify ./report/finding-FINDING_ID.zip
```

Не называй finding подтверждённым по тексту LLM или scanner output. Проверь verification status и связанные evidence.

В финальном ответе укажи:

- выполненные команды и их результат;
- workspace, engagement, budget, workflow/action IDs, если они созданы;
- текущее состояние и расход бюджета;
- новые exchanges/findings или причину их отсутствия;
- blockers, approvals и оставшиеся фоновые процессы;
- пути к созданным отчётам и временным файлам.

## Остановись при

- out-of-scope или неожиданной цели;
- `unknown_outcome` у side-effecting action;
- повторяющихся provider/schema errors;
- отсутствии подтверждения для рискованного действия;
- обнаружении секрета в выводе;
- исчерпании бюджета или необходимости расширить scope.

При incident recovery используй `docs/operations.md`, а не повторяй side effect вслепую.
