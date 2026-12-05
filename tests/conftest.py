"""Тестовый стенд: домен, мок-LLM и приложение — настоящие HTTP-серверы (uvicorn в потоках)
поверх настоящих PostgreSQL (база nimbus_test) и Qdrant (коллекции с префиксом test_<run>_).
Секреты не нужны, платных вызовов нет. Каждый тест работает в своём пространстве имён."""
from __future__ import annotations

import asyncio
import os
import socket
import tempfile
import threading
import time
import uuid
from pathlib import Path

import asyncpg
import pytest
import uvicorn
import yaml
from qdrant_client import QdrantClient

ROOT = Path(__file__).resolve().parents[1]
RUN = uuid.uuid4().hex[:6]
TOKENS = {u: f"tok_{u}_test_{RUN}" for u in ("alice", "anton", "olga", "boris")}


def _free_port() -> int:
    """Свободный локальный порт."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORTS = {k: _free_port() for k in ("app", "domain", "llm")}
os.environ.update({
    "APP_URL": f"http://127.0.0.1:{PORTS['app']}", "DOMAIN_URL_HOST": f"http://127.0.0.1:{PORTS['domain']}",
    "NIMBUS_TOKENS": ",".join(f"{u}:{t}" for u, t in TOKENS.items()),
    "APP_ADMIN_TOKEN": f"adm_app_{RUN}", "DOMAIN_ADMIN_TOKEN": f"adm_dom_{RUN}"})

# Импорты ниже читают окружение при загрузке модуля, поэтому идут после os.environ.update.
from agent.main import Settings, create_app  # noqa: E402
from domain.nimbus_domain import create_app as domain_app  # noqa: E402
from evalkit import client as C  # noqa: E402
from mockllm.mock_llm import app as llm_app  # noqa: E402


class Server:
    def __init__(self, app, port):
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                    lifespan="on", timeout_graceful_shutdown=2))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        """Запускает сервер и ждёт готовности."""
        self.thread.start()
        for _ in range(600):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("server did not start")

    def stop(self):
        """Останавливает сервер."""
        self.server.should_exit = True
        self.thread.join(15)


def make_test_config(**overrides) -> Path:
    """Тестовая конфигурация: мок-LLM и короткие таймауты."""
    raw = yaml.safe_load((ROOT / "configs" / "mock.yaml").read_text())
    raw["name"] = "test"
    raw["llm"].update({"base_url": f"http://127.0.0.1:{PORTS['llm']}/v1", "first_chunk_timeout_s": 2,
                       "call_timeout_s": 4, "max_retries": 2, "backoff_base_s": 0.05, "queue_timeout_s": 5})
    raw["budgets"].update({"request_deadline_s": 20})
    for k, v in overrides.items():
        raw[k].update(v)
    p = Path(tempfile.mkdtemp()) / "test.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True))
    return p


def start_app(config_path: Path, write_retries: int = 1) -> Server:
    """Запускает приложение на тестовой БД и коллекциях."""
    s = Settings(config=str(config_path), database_url=os.environ["TEST_DATABASE_URL"],
                 qdrant_url=os.environ["QDRANT_URL"],
                 qdrant_prefix=f"test_{RUN}_", domain_url=os.environ["DOMAIN_URL_HOST"],
                 tokens=os.environ["NIMBUS_TOKENS"], admin_token=os.environ["APP_ADMIN_TOKEN"],
                 state_file=str(ROOT / "data" / "service_state.json"), write_retries=write_retries)
    return Server(create_app(s), PORTS["app"]).start()


def _fresh_test_storage():
    """Чистая тестовая БД и удаление тестовых коллекций прошлых запусков (рабочие данные не трогаются)."""
    async def go():
        """Создаёт тестовую БД при необходимости и очищает её схему."""
        url = os.environ["TEST_DATABASE_URL"]
        base, _, dbname = url.rpartition("/")
        admin = await asyncpg.connect(base + "/postgres")  # тестовая БД создаётся здесь, без init-скриптов и bind-mount
        if not await admin.fetchval("select 1 from pg_database where datname=$1", dbname):
            await admin.execute(f'create database "{dbname}"')
        await admin.close()
        c = await asyncpg.connect(url)
        await c.execute("drop schema public cascade; create schema public;")
        await c.close()
    asyncio.run(go())
    # удаляем тестовые коллекции Qdrant прошлых запусков
    q = QdrantClient(url=os.environ["QDRANT_URL"])
    for col in q.get_collections().collections:
        if col.name.startswith("test_"):
            q.delete_collection(col.name)


@pytest.fixture(scope="session")
def stack():
    """Домен, мок-LLM и приложение на время сессии тестов."""
    # поднимаем домен, мок-LLM и приложение на чистом хранилище
    _fresh_test_storage()
    db = Path(tempfile.mkdtemp()) / "domain.db"
    dom = Server(domain_app(db, ROOT / "data" / "service_state.json", {t: u for u, t in TOKENS.items()},
                            os.environ["DOMAIN_ADMIN_TOKEN"]), PORTS["domain"]).start()
    llm = Server(llm_app, PORTS["llm"]).start()
    cfg = make_test_config()
    app = start_app(cfg)
    # заполняем исходное состояние сервиса и индекс базы знаний
    C.admin_domain("POST", "/admin/seed?ns=main")
    C.admin_app("POST", "/admin/seed", timeout=300)
    st = {"app": app, "domain": dom, "llm": llm, "config": cfg}
    yield st
    # после сессии останавливаем все серверы
    st["app"].stop()
    llm.stop()
    dom.stop()


@pytest.fixture()
def ns(stack):
    """Новое тестовое пространство имён с исходным состоянием."""
    name = f"t-{uuid.uuid4().hex[:10]}"
    C.admin_domain("POST", f"/admin/namespaces/{name}/reset")
    return name


def restart_app(stack, **kw):
    """Перезапуск приложения (те же БД и коллекции)."""
    stack["app"].stop()
    stack["app"] = start_app(stack["config"], **kw)


def evidence(ns: str) -> dict:
    """Журналы и состояние пространства имён."""
    return C.admin_app("GET", f"/admin/evidence/{ns}")


def domain_tickets(ns: str) -> list:
    """Обращения, созданные в пространстве имён."""
    return C.admin_domain("GET", f"/admin/namespaces/{ns}/tickets")
