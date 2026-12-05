"""NimbusDesk — внешний учебный HTTP-сервис предметной области.

[ASSIGNMENT §0] «небольшой отдельный HTTP-сервис поверх выданного service_state.json:
готовые данные, чтение состояния и сохранение новых обращений».
[ASSIGNMENT §5] «Внешний учебный HTTP-сервис должен поддерживать контракт идемпотентности».

Хранилище — SQLite-файл в отдельном томе (`domain_data`): это «чужая» система, у неё своя
база, агент к ней ходит только по HTTP.

Пространства имён (X-Namespace): `main` — рабочие данные; eval/тесты создают своё
пространство и сбрасывают его к исходному состоянию, не трогая `main` и чужие прогоны.

Аутентификация: непрозрачные bearer-токены из окружения (NIMBUS_TOKENS=alice:tok,...).
Организация и роль берутся только из токена, никакой аргумент запроса их не меняет.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import BaseModel, ConfigDict, Field

STATE_FILE = Path(os.environ.get("NIMBUS_STATE_FILE", "/srv/data/service_state.json"))
DB_FILE = Path(os.environ.get("NIMBUS_DB", "/var/lib/nimbus/domain.db"))
ADMIN_TOKEN = os.environ.get("DOMAIN_ADMIN_TOKEN", "")
SERVICE_IDS = ("upload", "auth", "search")
TICKET_ID_START = 1000


def parse_tokens(raw: str) -> dict[str, str]:
    """'alice:tokA,boris:tokB' -> {tokA: alice, tokB: boris}."""
    out: dict[str, str] = {}
    for part in filter(None, (p.strip() for p in raw.split(","))):
        user, _, token = part.partition(":")
        if user and token:
            out[token] = user
    return out


class TicketIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: Literal["upload", "auth", "search"]
    subject: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=3, max_length=4000)
    priority: Literal["P1", "P2", "P3"]


class FaultIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["lost_write_response_once", "http_500", "slow"]
    count: int = Field(default=1, ge=1, le=100)
    endpoint: Literal["account", "status", "ticket_get", "ticket_create", "any"] = "any"
    delay_s: float = Field(default=0.0, ge=0, le=60)


SCHEMA = """
create table if not exists namespaces (ns text primary key, created_at real);
create table if not exists accounts (ns text, tenant_id text, name text, plan text, region text,
  storage_used_gib real, storage_limit_gib real, primary key (ns, tenant_id));
create table if not exists service_statuses (ns text, service_id text, region text, status text,
  incident_id text, description text, primary key (ns, service_id, region));
create table if not exists tickets (ns text, ticket_id text, user_id text, tenant_id text,
  service_id text, subject text, description text, priority text, status text,
  created_at real, idempotency_key text, request_hash text, seeded integer default 0,
  primary key (ns, ticket_id));
create unique index if not exists tickets_idem on tickets(ns, user_id, idempotency_key)
  where idempotency_key is not null;
create table if not exists faults (id integer primary key autoincrement, ns text, type text,
  endpoint text, remaining integer, delay_s real);
"""


class Store:
    def __init__(self, db_file: Path, state_file: Path):
        db_file.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_file, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("pragma journal_mode=wal")
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()
        self.state = json.loads(state_file.read_text(encoding="utf-8"))
        self.identities = {i["user_id"]: i for i in self.state["identities"]}

    @contextmanager
    def tx(self):
        """Транзакция SQLite под блокировкой."""
        with self.lock:
            self.conn.execute("begin immediate")
            try:
                yield self.conn
                self.conn.execute("commit")
            except BaseException:
                self.conn.execute("rollback")
                raise

    def q(self, sql: str, *args):
        """Запрос на чтение."""
        with self.lock:
            return self.conn.execute(sql, args).fetchall()

    # [ASSIGNMENT §1] make seed: повторный запуск не создаёт дубликаты и не уничтожает новые обращения.
    def seed(self, ns: str, reset: bool = False) -> dict:
        """Загружает исходное состояние в пространство имён."""
        st = self.state
        with self.tx() as c:
            # при сбросе очищаем данные пространства, затем регистрируем его
            if reset:
                for t in ("accounts", "service_statuses", "tickets", "faults"):
                    c.execute(f"delete from {t} where ns=?", (ns,))
            c.execute("insert or ignore into namespaces values (?,?)", (ns, time.time()))
            for a in st["accounts"]:  # справочники: upsert из выданного файла
                c.execute("insert or replace into accounts values (?,?,?,?,?,?,?)",
                          (ns, a["tenant_id"], a["name"], a["plan"], a["region"],
                           a["storage_used_gib"], a["storage_limit_gib"]))
            for s in st["service_statuses"]:
                c.execute("insert or replace into service_statuses values (?,?,?,?,?,?)",
                          (ns, s["service_id"], s["region"], s["status"], s["incident_id"], s["description"]))
            inserted = 0
            for t in st["tickets"]:  # обращения: только insert-or-ignore, новые не трогаем
                cur = c.execute(
                    "insert or ignore into tickets (ns,ticket_id,user_id,tenant_id,service_id,subject,"
                    "description,priority,status,created_at,seeded) values (?,?,?,?,?,?,?,?,?,?,1)",
                    (ns, t["ticket_id"], t["user_id"], t["tenant_id"], t["service_id"], t["subject"],
                     t["description"], t["priority"], t["status"], 0.0))
                inserted += cur.rowcount
            total = c.execute("select count(*) from tickets where ns=?", (ns,)).fetchone()[0]
        return {"namespace": ns, "seed_tickets_inserted": inserted, "tickets_total": total}

    def take_fault(self, ns: str, endpoint: str) -> sqlite3.Row | None:
        """Забирает один сбой для эндпоинта, если он задан."""
        with self.tx() as c:
            row = c.execute("select * from faults where ns=? and remaining>0 and endpoint in (?, 'any') "
                            "order by id limit 1", (ns, endpoint)).fetchone()
            if row:
                c.execute("update faults set remaining=remaining-1 where id=?", (row["id"],))
            return row


def ticket_view(r: sqlite3.Row) -> dict:
    """Обращение в ответе API."""
    return {k: r[k] for k in ("ticket_id", "user_id", "tenant_id", "service_id", "subject",
                              "description", "priority", "status")}


def create_app(db_file: Path = DB_FILE, state_file: Path = STATE_FILE,
               tokens: dict[str, str] | None = None, admin_token: str = ADMIN_TOKEN) -> FastAPI:
    """Собирает FastAPI-приложение NimbusDesk."""
    # поднимаем хранилище, таблицу токенов и само приложение
    store = Store(db_file, state_file)
    token_map = tokens if tokens is not None else parse_tokens(os.environ.get("NIMBUS_TOKENS", ""))
    app = FastAPI(title="NimbusDesk domain API", version="1.0.0")
    app.state.store = store

    # зависимости FastAPI: пользователь, пространство имён, админ-доступ и сбои
    def identity(authorization: str = Header(default="")) -> dict:
        """Пользователь по bearer-токену."""
        token = authorization.removeprefix("Bearer ").strip()
        user_id = token_map.get(token)
        if not user_id or user_id not in store.identities:
            raise HTTPException(401, {"code": "unauthenticated"})
        return store.identities[user_id]

    def namespace(x_namespace: str = Header(default="main")) -> str:
        """Пространство имён из заголовка (должно существовать)."""
        if not store.q("select 1 from namespaces where ns=?", x_namespace):
            raise HTTPException(404, {"code": "namespace_not_found", "namespace": x_namespace})
        return x_namespace

    def admin(authorization: str = Header(default="")):
        """Пропускает только служебный токен."""
        if not admin_token or authorization.removeprefix("Bearer ").strip() != admin_token:
            raise HTTPException(403, {"code": "admin_only"})

    def fault_gate(ns: str, endpoint: str) -> sqlite3.Row | None:
        """Применяет заданный сбой: 500, задержка или потеря ответа."""
        f = store.take_fault(ns, endpoint)
        if f is None:
            return None
        if f["type"] == "http_500":
            raise HTTPException(500, {"code": "injected_fault"})
        if f["type"] == "slow":
            time.sleep(f["delay_s"])
            return None
        return f  # lost_write_response_once обрабатывается в create_ticket

    # рабочие эндпоинты предметной области
    @app.get("/health")
    def health():
        """Проверка доступности."""
        store.q("select 1")
        return {"status": "ok"}

    @app.get("/v1/account")
    def get_account(ident=Depends(identity), ns=Depends(namespace)):
        """Учётная запись организации пользователя."""
        fault_gate(ns, "account")
        r = store.q("select * from accounts where ns=? and tenant_id=?", ns, ident["tenant_id"])
        if not r:
            raise HTTPException(404, {"code": "account_not_found"})
        a = r[0]
        return {"tenant_id": a["tenant_id"], "name": a["name"], "plan": a["plan"], "region": a["region"],
                "storage_used_gib": a["storage_used_gib"], "storage_limit_gib": a["storage_limit_gib"],
                "user_id": ident["user_id"], "role": ident["role"]}

    @app.get("/v1/services/{service_id}/status")
    def get_status(service_id: str, region: str, ident=Depends(identity), ns=Depends(namespace)):
        """Состояние сервиса в регионе."""
        if service_id not in SERVICE_IDS:
            raise HTTPException(422, {"code": "unknown_service_id", "allowed": list(SERVICE_IDS)})
        fault_gate(ns, "status")
        r = store.q("select * from service_statuses where ns=? and service_id=? and region=?", ns, service_id, region)
        if not r:
            raise HTTPException(404, {"code": "status_not_found"})
        s = r[0]
        return {k: s[k] for k in ("service_id", "region", "status", "incident_id", "description")}

    @app.get("/v1/tickets/{ticket_id}")
    def get_ticket(ticket_id: str, ident=Depends(identity), ns=Depends(namespace)):
        """Обращение: владельцу или оператору своей организации."""
        fault_gate(ns, "ticket_get")
        r = store.q("select * from tickets where ns=? and ticket_id=?", ns, ticket_id)
        # [ASSIGNMENT §3] пользователь видит свои обращения; оператор — обращения своей организации;
        # чужая организация недоступна обеим ролям. 404 вместо 403: не подтверждаем существование.
        if r:
            t = r[0]
            own = t["user_id"] == ident["user_id"]
            operator_same_tenant = ident["role"] == "operator" and t["tenant_id"] == ident["tenant_id"]
            if own or operator_same_tenant:
                return ticket_view(t)
        raise HTTPException(404, {"code": "ticket_not_found_or_forbidden"})

    @app.post("/v1/tickets")
    def create_ticket(body: TicketIn, ident=Depends(identity), ns=Depends(namespace),
                      idempotency_key: str = Header(default="", alias="Idempotency-Key")):
        """Создание обращения с идемпотентностью по Idempotency-Key."""
        # проверяем ключ идемпотентности и считаем хэш тела запроса
        if not (8 <= len(idempotency_key) <= 200):
            raise HTTPException(400, {"code": "idempotency_key_required"})
        req_hash = hashlib.sha256(json.dumps(body.model_dump(), sort_keys=True, ensure_ascii=False)
                                  .encode()).hexdigest()
        fault = fault_gate(ns, "ticket_create")
        # повтор ключа: отдаём прежнее обращение или 409, если тело другое
        with store.tx() as c:
            prev =c.execute("select * from tickets where ns=? and user_id=? and idempotency_key=?",
                             (ns, ident["user_id"], idempotency_key)).fetchone()
            if prev is not None:
                if prev["request_hash"] != req_hash:
                    raise HTTPException(409, {"code": "idempotency_key_reused_with_different_body",
                                              "ticket_id": None})
                return JSONResponse({**ticket_view(prev), "idempotent_replay": True})
            # выдаём следующий номер и сохраняем новое обращение
            n = c.execute("select count(*) from tickets where ns=? and seeded=0", (ns,)).fetchone()[0]
            ticket_id = f"T{TICKET_ID_START + n}"
            c.execute("insert into tickets (ns,ticket_id,user_id,tenant_id,service_id,subject,description,"
                      "priority,status,created_at,idempotency_key,request_hash,seeded) "
                      "values (?,?,?,?,?,?,?,?,?,?,?,?,0)",
                      (ns, ticket_id, ident["user_id"], ident["tenant_id"], body.service_id, body.subject,
                       body.description, body.priority, "open", time.time(), idempotency_key, req_hash))
            row = c.execute("select * from tickets where ns=? and ticket_id=?", (ns, ticket_id)).fetchone()
        view = {**ticket_view(row), "idempotent_replay": False}
        if fault is not None and fault["type"] == "lost_write_response_once":
            # Запись уже зафиксирована, а ответ «теряется»: отдаём заголовки и обрываем тело.
            # Клиент получает RemoteProtocolError (incomplete chunked read) — классическая потеря ответа.
            def broken():
                """Начинает тело ответа и обрывает соединение."""
                yield b'{"ticket_id": "'
                raise ConnectionAbortedError("injected: connection lost after commit")
            return StreamingResponse(broken(), media_type="application/json")
        return JSONResponse(view, status_code=201)

    # ---------- служебные операции (только админ-токен; используются seed/eval/тестами) ----------
    @app.post("/admin/seed", dependencies=[Depends(admin)])
    def seed_main(ns: str = "main"):
        """Загрузка исходного состояния (без удаления новых обращений)."""
        return store.seed(ns, reset=False)

    @app.post("/admin/namespaces/{ns}/reset", dependencies=[Depends(admin)])
    def reset_ns(ns: str):
        """Сброс тестового пространства к исходному состоянию."""
        if ns == "main":
            raise HTTPException(400, {"code": "refuse_to_reset_main"})
        return store.seed(ns, reset=True)

    @app.post("/admin/namespaces/{ns}/faults", dependencies=[Depends(admin)])
    def add_fault(ns: str, f: FaultIn):
        """Добавить управляемый сбой в тестовое пространство."""
        if ns == "main":
            raise HTTPException(400, {"code": "faults_not_allowed_in_main"})
        with store.tx() as c:
            c.execute("insert into faults (ns,type,endpoint,remaining,delay_s) values (?,?,?,?,?)",
                      (ns, f.type, f.endpoint, f.count, f.delay_s))
        return {"ok": True}

    @app.get("/admin/namespaces/{ns}/tickets", dependencies=[Depends(admin)])
    def list_tickets(ns: str, created_only: bool = True):
        """Обращения пространства (для оценки)."""
        sql = "select * from tickets where ns=?" + (" and seeded=0" if created_only else "") + " order by created_at"
        return [{**ticket_view(r), "idempotency_key": r["idempotency_key"]} for r in store.q(sql, ns)]

    # приводим все ошибки к единому формату ответа
    @app.exception_handler(HTTPException)
    async def http_exc(_: Request, exc: HTTPException):
        """Все ошибки сервиса — в одном формате {"error": {"code": ...}}."""
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exc(_: Request, exc: RequestValidationError):
        """Ошибка схемы запроса — в том же формате, что и остальные ошибки."""
        return JSONResponse({"error": {"code": "validation_error", "detail": exc.errors()}}, status_code=422)

    return app


def _instrument(app: FastAPI) -> FastAPI:
    """Подключает трассировку, если задан OTLP-адрес."""
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not endpoint:
        return app
    provider = TracerProvider(resource=Resource.create({"service.name": "nimbus-domain"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    # заголовок Authorization в атрибуты спанов не попадает (инструментатор не пишет заголовки по умолчанию)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health")
    return app


def build() -> FastAPI:
    """Приложение с трассировкой (точка входа uvicorn)."""
    return _instrument(create_app())
