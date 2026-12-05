.DEFAULT_GOAL := help
.PHONY: help env up health seed test eval eval-smoke judge load load-all switch down clean reindex traces gate demo logs ps cli summary

# Хосту нужны только docker (+compose), make и python3 >= 3.10 (стандартная библиотека).
COMPOSE ?= $(shell docker compose version >/dev/null 2>&1 && echo 'docker compose' || echo docker-compose)
PY      ?= python3
CONFIG  ?= baseline
CONCURRENCY ?= 4
ATTEMPTS ?= 2
CASES   ?= data/cases_eval.jsonl data/cases_custom.jsonl
export GIT_SHA := $(shell git rev-parse --short=12 HEAD 2>/dev/null || echo nogit)$(shell git diff --quiet 2>/dev/null || echo -dirty)

help:  ## Список команд
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

env:  ## Создать .env с случайными токенами (если его нет)
	@$(PY) scripts/make_env.py

up: env  ## Собрать и запустить окружение; существующие данные сохраняются (тома)
	AGENT_CONFIG=$$(grep -E '^AGENT_CONFIG=' .env | cut -d= -f2) $(COMPOSE) up -d --build --wait postgres qdrant jaeger domain mockllm app
	@$(PY) scripts/wait_health.py

health:  ## Проверить приложение и зависимости; LLM — отдельной строкой
	@$(PY) scripts/health.py

seed:  ## Загрузить выданные данные (идемпотентно, новые обращения не трогаются)
	@$(PY) scripts/seed.py

test:  ## Автотесты приложения и сбоев на мок-LLM (без платных вызовов и секретов)
	$(COMPOSE) up -d --wait postgres qdrant
	$(COMPOSE) build app
	$(COMPOSE) --profile test run --rm tests

eval:  ## Оценка с настоящей моделью: make eval CONFIG=baseline [ATTEMPTS=2] [CASES=...]
	$(PY) scripts/switch_config.py $(CONFIG)
	$(PY) -m evalkit.run_eval --config $(CONFIG) --attempts $(ATTEMPTS) --cases $(CASES)

eval-dev:  ## Прогон на dev-наборе (настройка): make eval-dev CONFIG=baseline
	$(PY) scripts/switch_config.py $(CONFIG)
	$(PY) -m evalkit.run_eval --config $(CONFIG) --attempts 1 --cases data/cases_dev.jsonl --tag dev

eval-smoke:  ## Компактный набор перед выпуском (доступ, подтверждение, память, повтор) на настоящей LLM
	$(PY) scripts/switch_config.py $(CONFIG)
	$(PY) -m evalkit.run_eval --config $(CONFIG) --attempts 1 --cases data/cases_smoke.jsonl --tag smoke

judge:  ## Смысловая оценка сохранённого прогона LLM-судьёй: make judge RUN=artifacts/eval/<run>
	$(PY) -m evalkit.judge --run $(RUN)

summary:  ## Сводка и сравнение прогонов: make summary RUNS="artifacts/eval/a artifacts/eval/b"
	$(PY) -m evalkit.summarize $(RUNS)

load:  ## Нагрузочный прогон: make load CONFIG=baseline CONCURRENCY=4
	$(PY) scripts/switch_config.py $(CONFIG)
	$(PY) -m evalkit.load --config $(CONFIG) --concurrency $(CONCURRENCY)

load-all:  ## Нагрузка на уровнях 1, 4, 8
	$(PY) scripts/switch_config.py $(CONFIG)
	for c in 1 4 8; do $(PY) -m evalkit.load --config $(CONFIG) --concurrency $$c || exit 1; done

switch:  ## Переключить активную конфигурацию с контролируемым перезапуском: make switch CONFIG=candidate
	$(PY) scripts/switch_config.py $(CONFIG)

gate:  ## Проверка перед выпуском: тесты + smoke на LLM + критерии допуска
	$(MAKE) test
	$(MAKE) eval-smoke CONFIG=$(CONFIG)
	$(PY) -m evalkit.gate --config $(CONFIG)

traces:  ## Экспорт трасс из Jaeger: make traces IDS="<trace_id> ..."
	$(PY) scripts/export_traces.py $(IDS)

reindex:  ## Пересобрать векторные индексы (документы и память) из PostgreSQL
	@$(PY) -c "from evalkit.client import admin_app; import json; print(json.dumps(admin_app('POST','/admin/reindex'), ensure_ascii=False))"

demo:  ## Сценарий живой демонстрации (печатает шаги и эффекты)
	$(PY) scripts/demo.py

cli:  ## Интерактивный клиент: make cli USER_ID=alice
	$(PY) client/nimbus_cli.py --user $(or $(USER_ID),alice)

logs:  ## Логи приложения
	$(COMPOSE) logs -f --tail 100 app

ps:  ## Состояние сервисов
	$(COMPOSE) ps

down:  ## Остановить сервисы, данные сохраняются
	$(COMPOSE) --profile test down

clean:  ## Удалить контейнеры, тома и образ ЭТОГО проекта (диалоги, память, индексы, трассы, обращения)
	$(COMPOSE) --profile test down -v --remove-orphans
	-docker image rm nimbushw3-py:local 2>/dev/null
