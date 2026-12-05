"""Клиент API агента и сервиса NimbusDesk на стандартной библиотеке (для CLI, eval, load).

Время до первого текста клиент считает сам: от отправки запроса до первого события `delta`
с непустым текстом. Служебные события (meta/status) в TTFT не входят.
"""
from __future__ import annotations

import http.client
import json
import os
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env() -> dict:
    """Окружение процесса плюс .env (кавычки снимаются, как в compose)."""
    env = dict(os.environ)
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            if line.strip() and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":  # как docker compose: снять кавычки
                    v = v[1:-1]
                env.setdefault(k.strip(), v)
    return env


ENV = load_env()
APP_URL = ENV.get("APP_URL", "http://127.0.0.1:8000")
DOMAIN_URL = ENV.get("DOMAIN_URL_HOST", "http://127.0.0.1:8100")
TOKENS = {u: t for u, _, t in (p.partition(":") for p in ENV.get("NIMBUS_TOKENS", "").split(",") if ":" in p)}


class ApiError(Exception):
    def __init__(self, status: int, body):
        super().__init__(f"{status}: {body}")
        self.status, self.body = status, body


def _conn(base: str, timeout: float):
    """HTTP-соединение по базовому адресу."""
    u = urllib.parse.urlparse(base)
    return http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)


def request(method: str, path: str, *, base: str = APP_URL, user: str | None = None, ns: str = "main",
            body=None, headers: dict | None = None, timeout: float = 60.0):
    """JSON-запрос к API; ошибка HTTP — ApiError."""
    # собираем заголовки с токеном пользователя
    h ={"Content-Type": "application/json", "X-Namespace": ns, **(headers or {})}
    if user:
        h["Authorization"] = f"Bearer {TOKENS[user]}"
    path = urllib.parse.quote(path, safe="/?=&%:-_.~")
    # отправляем запрос и разбираем ответ, ошибку поднимаем исключением
    c = _conn(base, timeout)
    try:
        c.request(method, path, body=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
                  headers=h)
        r = c.getresponse()
        raw = r.read()
        is_json = r.getheader("Content-Type", "").startswith("application/json")
        data = json.loads(raw) if is_json else {"raw": raw.decode()[:500]}
        if r.status >= 400:
            raise ApiError(r.status, data)
        return data
    finally:
        c.close()


def admin_app(method, path, body=None, timeout=120.0):
    """Служебный запрос к приложению."""
    return request(method, path, body=body, headers={"X-Admin-Token": ENV["APP_ADMIN_TOKEN"]}, timeout=timeout)


def admin_domain(method, path, body=None):
    """Служебный запрос к NimbusDesk."""
    return request(method, path, base=DOMAIN_URL, body=body,
                   headers={"Authorization": f"Bearer {ENV['DOMAIN_ADMIN_TOKEN']}"})


@dataclass
class ChatResult:
    status: int
    events: list = field(default_factory=list)
    text: str = ""
    request_id: str | None = None
    conversation_id: str | None = None
    state: str | None = None
    stop_reason: str | None = None
    proposals: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    server_timings: dict = field(default_factory=dict)
    client_ttft_ms: float | None = None
    client_total_ms: float = 0.0
    retracted: int = 0
    error: dict | None = None
    config_version: str | None = None
    trace_id: str | None = None


def chat(user: str, message: str, *, ns: str = "main", conversation_id: str | None = None,
         idempotency_key: str | None = None, timeout: float = 120.0, on_event=None,
         disconnect_after_first_text: bool = False) -> ChatResult:
    """Сообщение агенту: читает поток SSE и замеряет время до первого текста."""
    # собираем тело запроса с необязательными полями диалога
    body ={"message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
    # открываем поток и отправляем сообщение, засекая время
    t0 =time.perf_counter()
    c = _conn(APP_URL, timeout)
    res = ChatResult(status=0)
    try:
        c.request("POST", "/v1/chat", body=json.dumps(body, ensure_ascii=False).encode(), headers={
            "Content-Type": "application/json", "Accept": "text/event-stream", "X-Namespace": ns,
            "Authorization": f"Bearer {TOKENS[user]}"})
        r = c.getresponse()
        res.status = r.status
        # отклонённый запрос возвращаем сразу, без чтения потока
        if r.status != 200:
            raw = r.read()
            res.error = json.loads(raw) if raw else {}
            res.state = "rejected"
            res.client_total_ms = (time.perf_counter() - t0) * 1000
            return res
        # читаем SSE построчно и собираем события из строк event/data
        ev, data_lines = None, []
        while True:
            line = r.readline()
            if not line:
                break
            line = line.decode().rstrip("\n").rstrip("\r")
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
            elif line == "" and ev:
                data = json.loads("\n".join(data_lines)) if data_lines else {}
                res.events.append({"t_ms": round((time.perf_counter() - t0) * 1000, 1), "event": ev, "data": data})
                if on_event:
                    on_event(ev, data)
                # раскладываем событие по полям результата
                if ev == "meta":
                    res.request_id, res.conversation_id = data.get("request_id"), data.get("conversation_id")
                    res.config_version, res.trace_id = data.get("config_version"), data.get("trace_id")
                elif ev == "delta" and data.get("text"):
                    if res.client_ttft_ms is None:
                        res.client_ttft_ms = (time.perf_counter() - t0) * 1000
                    res.text += data["text"]
                    if disconnect_after_first_text:
                        res.state = "client_disconnected"
                        break
                elif ev == "retract":
                    res.text, res.client_ttft_ms = "", None
                    res.retracted += 1
                elif ev == "proposal":
                    res.proposals.append(data)
                elif ev == "done":
                    res.state, res.sources = data.get("state"), data.get("sources") or []
                    res.usage, res.server_timings = data.get("usage") or {}, data.get("timings") or {}
                elif ev == "error":
                    res.state, res.stop_reason, res.error = data.get("state"), data.get("code"), data
                    res.usage = data.get("usage") or {}
                ev, data_lines = None, []
    except (TimeoutError, OSError) as e:
        res.state = res.state or "client_error"
        res.error = {"client_exception": type(e).__name__, "message": str(e)}
    finally:
        c.close()
        res.client_total_ms = (time.perf_counter() - t0) * 1000
    return res


def confirm(user: str, proposal: dict, idem_key: str, ns: str = "main") -> tuple[int, dict]:
    """Подтверждение предложения; возвращает (статус, тело)."""
    try:
        return 200, request("POST", f"/v1/proposals/{proposal['proposal_id']}/confirm", user=user, ns=ns,
                            body={"content_hash": proposal["content_hash"], "idempotency_key": idem_key})
    except ApiError as e:
        return e.status, e.body
