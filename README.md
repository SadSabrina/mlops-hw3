# ML Ops · ДЗ 3 · LLM-агент поддержки NimbusDesk

## Навигация для проверяющего

| Что смотреть | Где |
|---|---|
| Отчёт по шаблону (итог, числа, решение о выпуске) | [reports/REPORT.md](reports/REPORT.md) |
| Демонстрация: сценарий с командами и ожидаемыми эффектами | `make demo` → [scripts/demo.py](scripts/demo.py); сохранённый живой прогон — [artifacts/demo/demo-1204003412.md](artifacts/demo/demo-1204003412.md) |
| Разбор решения: что, где и почему сделано | [SOLUTION_sadiekh.md](SOLUTION_sadiekh.md) |
| Заявление об использовании ИИ | [AI_USE_STATEMENT.md](AI_USE_STATEMENT.md) |
| План эксперимента, шкала и ручная проверка судьи | [reports/EXPERIMENT_PLAN.md](reports/EXPERIMENT_PLAN.md), [reports/JUDGE_SCALE.md](reports/JUDGE_SCALE.md), [reports/JUDGE_MANUAL_REVIEW.md](reports/JUDGE_MANUAL_REVIEW.md) |
| Сравнение baseline и candidate | [artifacts/eval/compare__….md](artifacts/eval/compare__20261204-000258_baseline_eval_dda481__vs__20261204-000749_candidate_eval_9a40a4.md) |
| Конфигурации и критерии выпуска | [configs/baseline.yaml](configs/baseline.yaml), [configs/candidate.yaml](configs/candidate.yaml), [release/criteria.json](release/criteria.json) |
| Собственные сценарии | [data/cases_custom.jsonl](data/cases_custom.jsonl) |
| Трассы, нагрузка, решения gate | [artifacts/traces/](artifacts/traces/) (индекс [traces_index.txt](artifacts/traces_index.txt)), [artifacts/load/](artifacts/load/), [artifacts/release/](artifacts/release/) |
| Код | агент [app/agent/](app/agent/), NimbusDesk [domain/](domain/), имитатор LLM [mockllm/](mockllm/), оценка [evalkit/](evalkit/), тесты [tests/](tests/) |
| Условие задания | [ASSIGNMENT.md](ASSIGNMENT.md) |

Полный указатель артефактов — [REPORT.md, раздел 9](reports/REPORT.md#9-указатель-артефактов).

## Что это

```
 CLI (client/nimbus_cli.py) / eval / load            Jaeger UI :16686  ◀── OTLP ──┐
        │  HTTP + SSE, Bearer-токен, X-Namespace                                │
        ▼                                                                       │
 ┌─────────────── app (FastAPI, :8000) ─────────────────────────────────────────┤
 │ цикл агента: контекст → LLM ⇄ инструменты → поток ответа                     │
 │ бюджеты, повторы, отмена, идемпотентность, подтверждение обращений           │
 └──┬──────────────┬───────────────────┬────────────────────┬───────────────────┘
    │              │                   │                    │ OpenAI-совместимый API
    ▼              ▼                   ▼                    ▼
 PostgreSQL     Qdrant            domain (:8100)       OpenRouter: openai/gpt-4.1-mini
 источник       векторы:          NimbusDesk API       (или mockllm :8200 для тестов)
 истины         kb_chunks,        SQLite-том, токены,
                user_memory       Idempotency-Key, сбои
```

| Компонент | Образ / версия | Данные |
|---|---|---|
| app, domain, mockllm, tests | `nimbushw3-py:local` из [Dockerfile](Dockerfile) (python 3.12.16, [app/requirements.lock](app/requirements.lock)) | — |
| PostgreSQL | `postgres:17.12-bookworm` | том `nimbushw3_pg_data` (БД `nimbus_agent`, `nimbus_test`) |
| Qdrant | `qdrant/qdrant:v1.20.3` | том `nimbushw3_qdrant_data` |
| Jaeger (трассы) | `jaegertracing/all-in-one:1.76.0`, хранилище badger | том `nimbushw3_jaeger_data` |
| NimbusDesk | тот же python-образ | том `nimbushw3_domain_data` (SQLite) |
| Эмбеддинги | `paraphrase-multilingual-MiniLM-L12-v2` (fastembed/ONNX, CPU), запечён в образ | — |

Модель: `openai/gpt-4.1-mini` через OpenRouter. Нужные возможности: потоковый ответ (SSE), штатный вызов
инструментов (function calling, параллельные вызовы), контекст ≥ 8k токенов (бюджет входа — 6000), `usage` в потоке.
Свой сервер LLM не используется → отдельного GPU-профиля нет; локально всё работает на CPU (Mac M3 Pro, Colima 4 CPU / 8 ГБ).

## Запуск из чистого клона

Нужны: Docker (+ compose v2 плагином или `docker-compose`), `make`, `python3 >= 3.10` (только стандартная библиотека).

Сначала запустите Docker-демон, иначе `make up` упадёт с `Cannot connect to the Docker daemon`:
- macOS с Colima: `colima start --cpu 4 --memory 8`;
- macOS/Windows с Docker Desktop: открыть приложение Docker Desktop;
- Linux: `sudo systemctl start docker`.

Проверка: `docker info` отвечает без ошибки.

```bash
make env            # создаёт .env со случайными токенами пользователей; впишите OPENROUTER_API_KEY
make up             # сборка и запуск; данные в томах сохраняются между запусками
make seed           # исходное состояние NimbusDesk + индекс базы знаний (идемпотентно)
make health         # app, postgres, qdrant, domain — и отдельной строкой доступность LLM
make cli            # интерактивный клиент (USER_ID=alice|anton|olga|boris)
```

Без ключа: в `.env` поставьте `AGENT_CONFIG=mock` — агент работает на имитаторе (для контрактов, не для качества).

## Команды

| Команда | Что делает |
|---|---|
| `make up` | собрать и запустить окружение; тома сохраняются |
| `make health` | приложение и обязательные зависимости; LLM — отдельно (`/key` у OpenRouter, без генерации) |
| `make seed` | загрузить выданные данные; повтор не создаёт дубликатов и не трогает новые обращения |
| `make test` | 50 автотестов на мок-LLM: контракты, права, сбои, отмена, перезапуск. Без секретов и платных вызовов |
| `make eval CONFIG=baseline` | оценка с настоящей моделью: eval + собственные сценарии × `ATTEMPTS=2`, результаты в `artifacts/eval/` |
| `make judge RUN=artifacts/eval/<run>` | смысловая оценка прогона LLM-судьёй |
| `make summary RUNS="<a> <b>"` | сводка и сравнение прогонов |
| `make load CONFIG=baseline CONCURRENCY=4` | нагрузочный прогон (прогрев + 30 запросов), `artifacts/load/` |
| `make switch CONFIG=candidate` | переключить конфигурацию с контролируемым перезапуском `app` |
| `make gate CONFIG=candidate` | проверка перед выпуском: `make test` + smoke на настоящей LLM + критерии [release/criteria.json](release/criteria.json) |
| `make demo` | живая демонстрация: источник, состояние, память, подтверждение, потеря ответа, чужие данные, обновление документа, откат |
| `make traces IDS="..."` | экспорт трасс из Jaeger в `artifacts/traces/` |
| `make reindex` | пересобрать векторные индексы из PostgreSQL (удалённые факты не восстанавливаются) |
| `make down` | остановить сервисы, данные сохраняются |
| `make clean` | **удалить** контейнеры, тома и образ этого проекта |

### Что удаляет `make clean`

`docker compose down -v` проекта `nimbushw3` и образ `nimbushw3-py:local`: все диалоги, сообщения, память,
журналы запросов/LLM/инструментов (PostgreSQL), векторные индексы (Qdrant), трассы (Jaeger) и созданные
обращения NimbusDesk (SQLite). Другие проекты Docker, `.env` и `artifacts/` (сохранённые результаты) не трогаются.
После `make clean` нужны `make up && make seed`.

## Конфигурации

[configs/baseline.yaml](configs/baseline.yaml), [configs/candidate.yaml](configs/candidate.yaml) (одно отличие —
`retrieval.pre_retrieval`), [configs/mock.yaml](configs/mock.yaml). Модель, параметры генерации, таймауты, повторы,
бюджеты, параметры поиска и памяти — в YAML; подсказка — [prompts/system_v1.md](prompts/system_v1.md).
`config_version = <name>@sha256(yaml + подсказка + схема инструментов)`; `index_version` — от модели эмбеддингов
и параметров разбиения. Обе версии, а также `prompt_version`, `tools_version` и git SHA пишутся в каждый запрос.

## Тестовые идентичности

`alice`, `anton` — пользователи Aurora; `olga` — оператор Aurora; `boris` — пользователь Borealis.
Токены — непрозрачные строки из `.env` (`NIMBUS_TOKENS`), общие для приложения и NimbusDesk; регистрации/OAuth нет.

## Проверка выданных данных

```bash
python3 tools/validate_data.py
```

Данные — [data/](data/): выданные `knowledge.jsonl`, `service_state.json`, `cases_dev.jsonl`, `cases_eval.jsonl` (не изменялись);
свои — `cases_custom.jsonl` (17 сценариев, поле `detects` — какую ошибку ловит), `cases_smoke.jsonl` (набор для gate).
