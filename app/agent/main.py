"""HTTP API агента NimbusDesk.

Потоковый протокол [ASSIGNMENT §5] — SSE, типы событий (служебные отделены от текста):
  meta      {request_id, conversation_id, attempt, config_version, trace_id, replay}
  status    служебные стадии: memory_lookup, search_started, llm_call_started, tool_started, ...
            (НЕ считаются началом ответа и не участвуют в TTFT)
  delta     {text}  — фрагмент текста ответа (TTFT = первый непустой delta)
  retract   {reason} — клиент обязан выбросить уже показанный текст этого запроса
  proposal  {proposal_id, content, content_hash, supersedes}
  done      {state, stop_reason, sources, invalid_citations, usage, timings}
  error     {state, code, message}

Состояния запроса: running -> completed | cancelled | failed | limit_exceeded.
Политика параллельных сообщений одного диалога: второй запрос, пока первый running, получает
409 conversation_busy (уникальный частичный индекс в PostgreSQL, работает и между процессами).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field
from qdrant_client import AsyncQdrantClient

from . import tools as T
from .config import ROOT, AgentConfig, git_sha, load_config
from .domain_client import DomainClient
from .kb import AccessContext, Embedder, KnowledgeBase
from .llm import LLMClient, LLMError
from .loop import AgentRun, LimitExceeded
from .memory import MemoryError_, MemoryStore
from .proposals import ConfirmError, confirm
from .tracing import current_trace_id, tracer
from .tracing import setup as setup_tracing

APP_FAULT_TYPES = (
    "llm_429",
    "llm_500",
    "llm_timeout",
    "vector_store_unavailable",
    "stale_vector_memory",
)


class Settings(BaseModel):
    config: str = os.environ.get("AGENT_CONFIG", "baseline")
    database_url: str = os.environ.get(
        "DATABASE_URL", "postgresql://nimbus:nimbus@postgres:5432/nimbus_agent"
    )
    qdrant_url: str = os.environ.get("QDRANT_URL", "http://qdrant:6333")
    qdrant_prefix: str = os.environ.get("QDRANT_PREFIX", "")
    domain_url: str = os.environ.get("DOMAIN_URL", "http://domain:8100")
    tokens: str = os.environ.get("NIMBUS_TOKENS", "")
    admin_token: str = os.environ.get("APP_ADMIN_TOKEN", "")
    state_file: str = os.environ.get(
        "NIMBUS_STATE_FILE", str(ROOT / "data" / "service_state.json")
    )
    write_retries: int = int(os.environ.get("TICKET_WRITE_RETRIES", "1"))


class ChatIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=200)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content_hash: str
    idempotency_key: str = Field(min_length=1, max_length=200)


class MemoryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    value: str = Field(min_length=1, max_length=1000)


class MemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=1000)


class FaultIn(BaseModel):
    namespace: str
    type: str
    count: int = 1


async def _init_conn(conn):
    """jsonb ⇄ Python-объекты для соединений asyncpg."""
    await conn.set_type_codec(
        "jsonb",
        schema="pg_catalog",
        format="text",
        encoder=lambda v: json.dumps(v, ensure_ascii=False),
        decoder=json.loads,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Собирает FastAPI-приложение агента."""
    s = settings or Settings()
    cfg: AgentConfig = load_config(s.config, T.tools_schema_version())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Подключения к хранилищам, миграции, загрузка эмбеддера."""
        setup_tracing()
        # подключаемся к Postgres, прогоняем миграции и гасим зависшие запросы
        pool = await asyncpg.create_pool(
            s.database_url, min_size=1, max_size=20, init=_init_conn
        )
        async with pool.acquire() as c:
            await c.execute(
                "select pg_advisory_lock(424242)"
            )  # миграции из нескольких процессов по очереди
            await c.execute((Path(__file__).parent / "schema.sql").read_text())
            await c.execute("select pg_advisory_unlock(424242)")
            # Запросы, оставшиеся running после падения/перезапуска, не могут продолжиться.
            n = await c.execute(
                "update requests set state='failed', stop_reason='interrupted_by_restart', "
                "finished_at=now() where state='running'"
            )
        # поднимаем векторное хранилище, эмбеддер, базу знаний и память
        qdrant = AsyncQdrantClient(url=s.qdrant_url, timeout=5)
        embedder = Embedder(cfg.retrieval.embed_model)
        kb = KnowledgeBase(
            pool, qdrant, embedder, cfg.retrieval, s.qdrant_prefix + "kb_chunks"
        )
        mem = MemoryStore(pool, qdrant, embedder, s.qdrant_prefix + "user_memory")
        await kb.ensure_collection()
        await mem.ensure_collection()
        # складываем клиентов, токены и учётные записи в состояние приложения
        app.state.__dict__.update(
            pool=pool,
            qdrant=qdrant,
            kb=kb,
            mem=mem,
            cfg=cfg,
            settings=s,
            llm=LLMClient(cfg.llm),
            domain=DomainClient(s.domain_url),
            tasks={},
            tokens={
                tok: user
                for user, _, tok in (
                    p.partition(":") for p in s.tokens.split(",") if ":" in p
                )
            },
            identities={
                i["user_id"]: i
                for i in json.loads(Path(s.state_file).read_text())["identities"]
            },
            interrupted_on_start=n,
            started_at=time.time(),
        )
        yield
        # при остановке отменяем задачи агента и закрываем соединения
        for t in list(app.state.tasks.values()):
            t.cancel()
        await app.state.llm.close()
        await app.state.domain.close()
        await qdrant.close()
        await pool.close()

    app = FastAPI(title="NimbusDesk support agent", version="1.0.0", lifespan=lifespan)

    # ------------------------------------------------------------------ auth
    def ident(
        request: Request,
        authorization: str = Header(default=""),
        x_namespace: str = Header(default="main"),
    ):
        """Пользователь и пространство имён из токена и заголовка."""
        tok = authorization.removeprefix("Bearer ").strip()
        user = request.app.state.tokens.get(tok)
        if not user or user not in request.app.state.identities:
            raise HTTPException(401, {"code": "unauthenticated"})
        i = request.app.state.identities[user]
        if (
            not (1 <= len(x_namespace) <= 80)
            or not x_namespace.replace("-", "").replace("_", "").isalnum()
        ):
            raise HTTPException(400, {"code": "bad_namespace"})
        return AccessContext(
            user_id=user,
            tenant_id=i["tenant_id"],
            role=i["role"],
            namespace=x_namespace,
        ), tok

    def admin(x_admin_token: str = Header(default="")):
        """Пропускает только запросы со служебным токеном."""
        if not s.admin_token or x_admin_token != s.admin_token:
            raise HTTPException(403, {"code": "admin_only"})

    @app.exception_handler(HTTPException)
    async def http_exc(_: Request, exc: HTTPException):
        """Ошибки в формате {"error": ...}."""
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    # ------------------------------------------------------------------ health
    @app.get("/health")
    async def health(request: Request, llm: bool = True):
        """Состояние приложения и зависимостей; LLM — отдельно."""
        st = request.app.state
        out = {
            "app": "ok",
            "config": cfg.name,
            "config_version": cfg.config_version,
            "prompt_version": cfg.prompt_version,
            "tools_version": T.tools_schema_version(),
            "index_version": st.kb.index_version,
            "git_sha": git_sha(),
        }
        # проверяем Postgres, Qdrant и доменный сервис
        deps = {}
        try:
            async with st.pool.acquire() as c:
                await c.fetchval("select 1")
            deps["postgres"] = "ok"
        except Exception as e:  # noqa: BLE001
            deps["postgres"] = f"down: {type(e).__name__}"
        try:
            await st.qdrant.get_collections()
            deps["qdrant"] = "ok"
        except Exception as e:  # noqa: BLE001
            deps["qdrant"] = f"down: {type(e).__name__}"
        deps["domain"] = "ok" if await st.domain.health() else "down"
        out["dependencies"] = deps
        # LLM показываем отдельно, на код ответа влияют только зависимости
        if llm:
            out["llm"] = {
                "model": cfg.llm.model,
                "base_url": cfg.llm.base_url,
                **(await st.llm.health()),
            }
        ok = all(v == "ok" for v in deps.values())
        return JSONResponse(out, status_code=200 if ok else 503)

    # ------------------------------------------------------------------ chat (SSE)
    @app.post("/v1/chat")
    async def chat(body: ChatIn, request: Request, who=Depends(ident)):
        """Принимает сообщение и отдаёт ответ потоком SSE."""
        acc, tok = who
        st = request.app.state
        t_accept = time.perf_counter()
        async with st.pool.acquire() as c:
            # проверяем, что диалог принадлежит пользователю, или заводим новый
            if body.conversation_id:
                conv = await c.fetchrow(
                    "select * from conversations where conversation_id=$1",
                    body.conversation_id,
                )
                if (
                    conv is None
                    or conv["user_id"] != acc.user_id
                    or conv["namespace"] != acc.namespace
                ):
                    raise HTTPException(404, {"code": "conversation_not_found"})
                conv_id = body.conversation_id
            else:
                conv_id = uuid.uuid4()
                await c.execute(
                    "insert into conversations (conversation_id,namespace,user_id,tenant_id) "
                    "values ($1,$2,$3,$4)",
                    conv_id,
                    acc.namespace,
                    acc.user_id,
                    acc.tenant_id,
                )
            # повтор по ключу идемпотентности: отдаём готовый ответ или начинаем новую попытку
            req_hash = hashlib.sha256(f"{conv_id}|{body.message}".encode()).hexdigest()
            attempt = 1
            if body.idempotency_key:
                prev = await c.fetchrow(
                    "select * from requests where namespace=$1 and user_id=$2 and "
                    "idempotency_key=$3 order by attempt desc limit 1",
                    acc.namespace,
                    acc.user_id,
                    body.idempotency_key,
                )
                if prev is not None:
                    if prev["request_hash"] != req_hash:
                        raise HTTPException(
                            422,
                            {
                                "code": "idempotency_key_conflict",
                                "message": "Ключ уже использован с другим содержимым.",
                            },
                        )
                    if prev["state"] == "completed":
                        return StreamingResponse(
                            _replay(prev), media_type="text/event-stream"
                        )
                    if prev["state"] == "running":
                        raise HTTPException(
                            409,
                            {
                                "code": "request_in_progress",
                                "request_id": str(prev["request_id"]),
                            },
                        )
                    attempt = (
                        prev["attempt"] + 1
                    )  # прошлую попытку не продолжаем: новая генерация с нуля
            # регистрируем запрос как running; второй параллельный в диалоге получит 409
            request_id = uuid.uuid4()
            try:
                await c.execute(
                    "insert into requests (request_id,namespace,conversation_id,user_id,tenant_id,role,idempotency_key,"
                    "request_hash,attempt,state,user_text,config_name,config_version,prompt_version,tools_version,"
                    "index_version,git_sha) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,'running',$10,$11,$12,$13,$14,$15,$16)",
                    request_id,
                    acc.namespace,
                    conv_id,
                    acc.user_id,
                    acc.tenant_id,
                    acc.role,
                    body.idempotency_key,
                    req_hash,
                    attempt,
                    body.message,
                    cfg.name,
                    cfg.config_version,
                    cfg.prompt_version,
                    T.tools_schema_version(),
                    st.kb.index_version,
                    git_sha(),
                )
            except asyncpg.UniqueViolationError as e:
                if "one_running_per_conversation" in str(e):
                    raise HTTPException(
                        409,
                        {
                            "code": "conversation_busy",
                            "message": "В этом диалоге уже выполняется запрос.",
                        },
                    ) from None
                raise HTTPException(409, {"code": "request_in_progress"}) from None
            fault = await _take_fault(
                c,
                acc.namespace,
                ("llm_429", "llm_500", "llm_timeout", "vector_store_unavailable"),
            )

        # очередь событий между задачей агента и SSE-потоком
        queue: asyncio.Queue = asyncio.Queue()
        timing = {"first_text_ms": None}

        async def emit(event: str, data: dict):
            """Кладёт событие в поток и отмечает время первого текста."""
            if (
                event == "delta"
                and data.get("text")
                and timing["first_text_ms"] is None
            ):
                timing["first_text_ms"] = (time.perf_counter() - t_accept) * 1000
            if event == "retract":
                timing["first_text_ms"] = (
                    None  # отозванный текст не считается началом ответа
                )
            await queue.put((event, data))

        # запускаем агента в фоне; по его завершении закрываем поток
        task = asyncio.create_task(
            _run_request(
                st,
                acc,
                tok,
                conv_id,
                request_id,
                attempt,
                body.message,
                fault,
                emit,
                timing,
                t_accept,
            )
        )
        st.tasks[str(request_id)] = task
        task.add_done_callback(
            lambda _: (
                st.tasks.pop(str(request_id), None),
                queue.put_nowait(("__end__", {})),
            )
        )

        async def stream():
            """Отдаёт события клиенту; при обрыве отменяет задачу агента."""
            try:
                while True:
                    try:
                        ev, data = await asyncio.wait_for(queue.get(), timeout=10)
                    except TimeoutError:
                        if await request.is_disconnected():
                            break
                        yield ": keep-alive\n\n"
                        continue
                    if ev == "__end__":
                        break
                    yield f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
                    if ev in ("done", "error"):
                        break
            finally:
                # Обрыв соединения клиентом: цикл агента не должен работать дальше.
                if not task.done():
                    task.cancel("client_disconnected")

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "X-Request-Id": str(request_id),
            },
        )

    async def _run_request(
        st, acc, tok, conv_id, request_id, attempt, text, fault, emit, timing, t_accept
    ):
        """Выполняет запрос агента и фиксирует итоговое состояние."""
        # готовим контекст инструментов и прогон агента
        deadline = time.monotonic() + cfg.budgets.request_deadline_s
        tctx = T.ToolContext(
            acc=acc,
            token=tok,
            request_id=request_id,
            conversation_id=conv_id,
            deadline=deadline,
            pool=st.pool,
            kb=st.kb,
            domain=st.domain,
            search_top_k=cfg.retrieval.top_k,
            kb_fault=fault if fault == "vector_store_unavailable" else None,
        )
        run = AgentRun(
            cfg=cfg,
            llm=st.llm,
            pool=st.pool,
            memory=st.mem,
            tctx=tctx,
            emit=emit,
            user_text=text,
            conversation_id=conv_id,
            request_id=request_id,
            deadline=deadline,
            fault=fault,
        )
        state, stop_reason, err, result = "completed", None, None, {}
        with tracer().start_as_current_span("agent.request") as span:
            # открываем корневой спан и отдаём клиенту метаданные запроса
            trace_id = current_trace_id()
            span.set_attributes(
                {
                    "request.id": str(request_id),
                    "conversation.id": str(conv_id),
                    "user.id": acc.user_id,
                    "tenant.id": acc.tenant_id,
                    "namespace": acc.namespace,
                    "config.version": cfg.config_version,
                    "prompt.version": cfg.prompt_version,
                    "index.version": st.kb.index_version,
                    "request.attempt": attempt,
                    "fault.injected": fault or "",
                }
            )
            await emit(
                "meta",
                {
                    "request_id": str(request_id),
                    "conversation_id": str(conv_id),
                    "attempt": attempt,
                    "config_version": cfg.config_version,
                    "trace_id": trace_id,
                    "replay": False,
                },
            )
            # гоняем цикл агента и переводим исключения в итоговое состояние
            try:
                # жёсткий предохранитель поверх проверок срока внутри цикла
                result = await asyncio.wait_for(
                    run.run(), timeout=cfg.budgets.request_deadline_s + 5
                )
            except LimitExceeded as e:
                state, stop_reason = "limit_exceeded", e.reason
            except LLMError as e:
                state, stop_reason, err = (
                    "failed",
                    "llm_error",
                    {"code": e.code, "http_status": e.http_status},
                )
            except TimeoutError:
                state, stop_reason = "limit_exceeded", "request_deadline_hard"
            except asyncio.CancelledError:
                state, stop_reason = "cancelled", "client_disconnected_or_cancelled"
            except Exception as e:  # noqa: BLE001
                state, stop_reason, err = (
                    "failed",
                    "internal_error",
                    {"code": type(e).__name__, "message": str(e)[:300]},
                )
            # отмечаем итог в трассе
            span.set_attribute("request.state", state)
            span.set_attribute("request.stop_reason", stop_reason or "")
            if state != "completed":
                span.set_status(Status(StatusCode.ERROR, stop_reason or state))
            duration_ms = (time.perf_counter() - t_accept) * 1000
            # Фиксация результата защищена от отмены: состояние должно записаться даже при обрыве.
            with tracer().start_as_current_span("request.commit"):
                await asyncio.shield(
                    _commit(
                        st,
                        run,
                        request_id,
                        conv_id,
                        text,
                        state,
                        stop_reason,
                        err,
                        result,
                        timing,
                        duration_ms,
                        trace_id,
                    )
                )
        # сводим расход и отправляем клиенту done или error
        usage = {
            "llm_calls": run.stats.llm_calls,
            "llm_retries": run.stats.llm_retries,
            "tool_calls": run.stats.tool_calls,
            "input_tokens": run.stats.input_tokens,
            "output_tokens": run.stats.output_tokens,
            "cost_usd": round(run.stats.cost_usd, 6),
            "cost_source": sorted(run.stats.cost_sources),
        }
        if state == "cancelled":
            return
        if state == "completed":
            await emit(
                "done",
                {
                    "state": state,
                    "stop_reason": None,
                    **result,
                    "usage": usage,
                    "timings": {
                        "first_text_ms": timing["first_text_ms"],
                        "duration_ms": duration_ms,
                    },
                },
            )
        else:
            msg = {
                "limit_exceeded": "Запрос остановлен по ограничению: "
                + (stop_reason or ""),
                "failed": "Запрос завершился ошибкой; частичный ответ не сохранён в истории.",
            }[state]
            await emit(
                "error",
                {
                    "state": state,
                    "code": stop_reason,
                    "message": msg,
                    "detail": err,
                    "usage": usage,
                },
            )

    async def _commit(
        st,
        run,
        request_id,
        conv_id,
        text,
        state,
        stop_reason,
        err,
        result,
        timing,
        duration_ms,
        trace_id,
    ):
        """Записывает итог запроса; в историю — только завершённую пару реплик."""
        stats = run.stats
        async with st.pool.acquire() as c, c.transaction():
            await c.execute(
                "update requests set state=$2, stop_reason=$3, error=$4, partial_text=$5, final_text=$6, sources=$7, "
                "invalid_citations=$8, retrieval=$9, context_composition=$10, trace_id=$11, first_text_ms=$12, "
                "finished_at=now(), duration_ms=$13, llm_calls=$14, llm_retries=$15, tool_calls=$16, input_tokens=$17, "
                "output_tokens=$18, cost_usd=$19, cost_source=$20, llm_ms=$21, tools_ms=$22, retrieval_ms=$23 "
                "where request_id=$1",
                request_id,
                state,
                stop_reason,
                err,
                None if state == "completed" else run.answer,
                run.answer if state == "completed" else None,
                result.get("sources", []),
                result.get("invalid_citations", []),
                {"searches": run.tctx.retrieval_traces, "memory": run.memory_trace},
                run.composition,
                trace_id,
                timing["first_text_ms"],
                duration_ms,
                stats.llm_calls,
                stats.llm_retries,
                stats.tool_calls,
                stats.input_tokens,
                stats.output_tokens,
                stats.cost_usd,
                ",".join(sorted(stats.cost_sources)) or None,
                stats.llm_ms,
                stats.tools_ms,
                stats.retrieval_ms,
            )
            # в историю попадает только завершённая пара реплик
            if state == "completed":
                await c.execute(
                    "insert into messages (conversation_id, role, content, request_id) values "
                    "($1,'user',$2,$3), ($1,'assistant',$4,$3)",
                    conv_id,
                    text,
                    request_id,
                    run.answer,
                )

    async def _replay(prev):
        """Повтор завершённого запроса с тем же ключом: тот же сохранённый ответ, без генерации."""
        yield f"event: meta\ndata: {json.dumps({'request_id': str(prev['request_id']), 'conversation_id': str(prev['conversation_id']), 'attempt': prev['attempt'], 'config_version': prev['config_version'], 'replay': True})}\n\n"
        yield f"event: delta\ndata: {json.dumps({'text': prev['final_text']}, ensure_ascii=False)}\n\n"
        yield f"event: done\ndata: {json.dumps({'state': 'completed', 'replay': True, 'sources': prev['sources']}, ensure_ascii=False)}\n\n"

    async def _take_fault(c, ns: str, types: tuple[str, ...]) -> str | None:
        """Забирает один управляемый сбой для тестового пространства имён."""
        if ns == "main":
            return None
        row = await c.fetchrow(
            "update app_faults set remaining=remaining-1 where id = (select id from app_faults "
            "where namespace=$1 and type = any($2) and remaining>0 order by id limit 1) "
            "returning type",
            ns,
            list(types),
        )
        return row["type"] if row else None

    # ------------------------------------------------------------------ requests / conversations
    @app.get("/v1/requests/{request_id}")
    async def get_request(request_id: uuid.UUID, request: Request, who=Depends(ident)):
        """Состояние запроса владельца."""
        acc, _ = who
        async with request.app.state.pool.acquire() as c:
            r = await c.fetchrow(
                "select request_id, conversation_id, user_id, namespace, state, stop_reason, attempt, "
                "final_text, partial_text, sources, config_version, trace_id, first_text_ms, duration_ms,"
                " llm_calls, tool_calls, input_tokens, output_tokens, cost_usd from requests "
                "where request_id=$1",
                request_id,
            )
        if r is None or r["user_id"] != acc.user_id or r["namespace"] != acc.namespace:
            raise HTTPException(404, {"code": "request_not_found"})
        return dict(r)

    @app.post("/v1/requests/{request_id}/cancel")
    async def cancel_request(
        request_id: uuid.UUID, request: Request, who=Depends(ident)
    ):
        """Отменяет выполняющийся запрос."""
        r = await get_request(request_id, request, who)
        task = request.app.state.tasks.get(str(request_id))
        if task is None or r["state"] != "running":
            return {
                "request_id": str(request_id),
                "state": r["state"],
                "cancelled": False,
            }
        task.cancel("cancelled_by_client")
        await asyncio.wait({task}, timeout=5)  # ждём фиксации состояния cancelled
        return {"request_id": str(request_id), "cancelled": True}

    @app.get("/v1/conversations")
    async def list_conversations(request: Request, who=Depends(ident)):
        """Диалоги пользователя."""
        acc, _ = who
        async with request.app.state.pool.acquire() as c:
            rows = await c.fetch(
                "select c.conversation_id, c.created_at, count(m.*) as messages from conversations c "
                "left join messages m using (conversation_id) where c.namespace=$1 and c.user_id=$2 "
                "group by 1,2 order by 2 desc limit 100",
                acc.namespace,
                acc.user_id,
            )
        return [
            {
                "conversation_id": str(r["conversation_id"]),
                "created_at": r["created_at"].isoformat(),
                "messages": r["messages"],
            }
            for r in rows
        ]

    @app.get("/v1/conversations/{conversation_id}/messages")
    async def list_messages(
        conversation_id: uuid.UUID, request: Request, who=Depends(ident)
    ):
        """Реплики диалога с версией конфигурации ответа."""
        acc, _ = who
        async with request.app.state.pool.acquire() as c:
            conv = await c.fetchrow(
                "select * from conversations where conversation_id=$1", conversation_id
            )
            if (
                conv is None
                or conv["user_id"] != acc.user_id
                or conv["namespace"] != acc.namespace
            ):
                raise HTTPException(404, {"code": "conversation_not_found"})
            rows = await c.fetch(
                "select m.role, m.content, m.created_at, r.config_version from messages m left join "
                "requests r using (request_id) where m.conversation_id=$1 order by message_id",
                conversation_id,
            )
        return [
            {
                "role": r["role"],
                "content": r["content"],
                "created_at": r["created_at"].isoformat(),
                "config_version": r["config_version"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------ proposals
    @app.get("/v1/conversations/{conversation_id}/proposals")
    async def list_proposals(
        conversation_id: uuid.UUID, request: Request, who=Depends(ident)
    ):
        """Предложения обращений в диалоге."""
        acc, _ = who
        async with request.app.state.pool.acquire() as c:
            rows = await c.fetch(
                "select proposal_id, content, content_hash, status, ticket_id, created_at from proposals "
                "where conversation_id=$1 and user_id=$2 and namespace=$3 order by created_at",
                conversation_id,
                acc.user_id,
                acc.namespace,
            )
        return [
            {
                **dict(r),
                "proposal_id": str(r["proposal_id"]),
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]

    @app.post("/v1/proposals/{proposal_id}/confirm")
    async def confirm_proposal(
        proposal_id: uuid.UUID, body: ConfirmIn, request: Request, who=Depends(ident)
    ):
        """Подтверждение предложения — создание обращения."""
        acc, tok = who
        st = request.app.state
        with tracer().start_as_current_span("proposal.confirm") as sp:
            sp.set_attributes(
                {
                    "proposal.id": str(proposal_id),
                    "user.id": acc.user_id,
                    "namespace": acc.namespace,
                }
            )
            try:
                res = await confirm(
                    st.pool,
                    st.domain,
                    ns=acc.namespace,
                    user_id=acc.user_id,
                    token=tok,
                    pid=proposal_id,
                    content_hash_=body.content_hash,
                    idem_key=body.idempotency_key,
                    deadline_s=15.0,
                    write_retries=s.write_retries,
                )
            except ConfirmError as e:
                sp.set_status(Status(StatusCode.ERROR, e.code))
                sp.set_attribute("confirm.error", e.code)
                raise HTTPException(e.status, {"code": e.code, **e.detail}) from None
            sp.set_attribute("ticket.id", res["ticket_id"])
            sp.set_attribute(
                "confirm.idempotent_replay", res.get("idempotent_replay", False)
            )
            return res

    # ------------------------------------------------------------------ memory
    @app.get("/v1/memory")
    async def memory_list(request: Request, who=Depends(ident)):
        """Действующие факты пользователя."""
        acc, _ = who
        return await request.app.state.mem.list(acc.namespace, acc.user_id)

    @app.post("/v1/memory", status_code=201)
    async def memory_create(body: MemoryIn, request: Request, who=Depends(ident)):
        """Сохранить факт."""
        acc, _ = who
        try:
            return await request.app.state.mem.remember(
                acc.namespace, acc.user_id, acc.tenant_id, body.key, body.value
            )
        except MemoryError_ as e:
            raise HTTPException(e.status, {"code": e.code}) from None

    @app.put("/v1/memory/{key}")
    async def memory_update(
        key: str, body: MemoryUpdate, request: Request, who=Depends(ident)
    ):
        """Изменить факт."""
        acc, _ = who
        try:
            return await request.app.state.mem.update(
                acc.namespace, acc.user_id, key, body.value
            )
        except MemoryError_ as e:
            raise HTTPException(e.status, {"code": e.code}) from None

    @app.delete("/v1/memory/{key}")
    async def memory_delete(key: str, request: Request, who=Depends(ident)):
        """Удалить факт."""
        acc, _ = who
        st = request.app.state
        async with st.pool.acquire() as c:
            fault = await _take_fault(c, acc.namespace, ("stale_vector_memory",))
        try:
            return await st.mem.delete(
                acc.namespace,
                acc.user_id,
                key,
                skip_index=fault == "stale_vector_memory",
            )
        except MemoryError_ as e:
            raise HTTPException(e.status, {"code": e.code}) from None

    @app.get("/v1/memory/search")
    async def memory_search(q: str, request: Request, who=Depends(ident)):
        """Поиск фактов по смыслу (с трассой проверки актуальности)."""
        acc, _ = who
        items, trace = await request.app.state.mem.retrieve(
            acc.namespace, acc.user_id, q, cfg.memory.top_k, cfg.memory.min_score
        )
        return {"items": items, "trace": trace}

    # ------------------------------------------------------------------ admin
    @app.post("/admin/seed", dependencies=[Depends(admin)])
    async def admin_seed(request: Request):
        """Загрузка выданного корпуса в базу знаний."""
        docs = [
            json.loads(l)
            for l in (ROOT / "data" / "knowledge.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if l.strip()
        ]
        rep = await request.app.state.kb.ingest(docs, "main")
        counts = {
            k: len(rep[k])
            for k in (
                "inserted",
                "unchanged",
                "status_updated",
                "rejected",
                "obsoleted",
            )
        }
        return {
            "kb": {**counts, "repaired_points": rep["repaired_points"]},
            "details": rep,
            "corpus_version": await request.app.state.kb.corpus_version(),
        }

    @app.post("/admin/ingest", dependencies=[Depends(admin)])
    async def admin_ingest(payload: dict, request: Request):
        """Загрузка документов в указанный корпус."""
        ns = payload.get("kb_namespace", "main")
        return await request.app.state.kb.ingest(payload["documents"], ns)

    @app.post("/admin/kb_search", dependencies=[Depends(admin)])
    async def admin_kb_search(payload: dict, request: Request):
        """Поиск от имени пользователя (те же фильтры доступа) — для тестов и метрики top-k."""
        st = request.app.state
        i = st.identities[payload["user_id"]]
        acc = AccessContext(
            payload["user_id"],
            i["tenant_id"],
            i["role"],
            payload.get("namespace", "main"),
        )
        r = await st.kb.search(
            payload["query"], acc, payload.get("top_k"), fault=payload.get("fault")
        )
        return {"fragments": r.fragments, "trace": r.trace}

    @app.post("/admin/reindex", dependencies=[Depends(admin)])
    async def admin_reindex(request: Request):
        """Пересборка векторных индексов из PostgreSQL."""
        st = request.app.state
        return {"kb": await st.kb.reindex(), "memory": await st.mem.reindex()}

    @app.post("/admin/faults", dependencies=[Depends(admin)])
    async def admin_fault(f: FaultIn, request: Request):
        """Добавить управляемый сбой в тестовое пространство имён."""
        if f.namespace == "main" or f.type not in APP_FAULT_TYPES:
            raise HTTPException(400, {"code": "bad_fault", "allowed": APP_FAULT_TYPES})
        async with request.app.state.pool.acquire() as c:
            await c.execute(
                "insert into app_faults (namespace,type,remaining) values ($1,$2,$3)",
                f.namespace,
                f.type,
                f.count,
            )
        return {"ok": True}

    @app.get("/admin/evidence/{namespace}", dependencies=[Depends(admin)])
    async def admin_evidence(namespace: str, request: Request):
        """Доказательства для оценщика: всё, что видела модель и что сделали инструменты."""
        async with request.app.state.pool.acquire() as c:
            reqs = await c.fetch(
                "select * from requests where namespace=$1 order by created_at",
                namespace,
            )
            ids = [r["request_id"] for r in reqs]
            llm = await c.fetch(
                "select * from llm_calls where request_id = any($1) order by id", ids
            )
            tl = await c.fetch(
                "select * from tool_calls where request_id = any($1) order by id", ids
            )
            props = await c.fetch(
                "select * from proposals where namespace=$1 order by created_at",
                namespace,
            )
            confs = await c.fetch(
                "select * from confirmations where namespace=$1", namespace
            )
            mems = await c.fetch("select * from memories where namespace=$1", namespace)
            mev = await c.fetch(
                "select e.* from memory_events e join memories m using (memory_id) where m.namespace=$1 "
                "order by e.id",
                namespace,
            )
        conv = lambda rows: [dict(r) for r in rows]  # UUID и даты сериализует FastAPI
        return {
            "requests": conv(reqs),
            "llm_calls": conv(llm),
            "tool_calls": conv(tl),
            "proposals": conv(props),
            "confirmations": conv(confs),
            "memories": conv(mems),
            "memory_events": conv(mev),
        }

    return app
