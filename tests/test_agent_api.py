"""Агент через HTTP API на мок-LLM: поток, инструменты, лимиты, сбои, подтверждение, параллельность,
отмена, перезапуск, права. Проверки — по событиям SSE, состоянию БД и журналам (evidence)."""
import json
import threading
import time
import uuid

import pytest

from evalkit import client as C
from tests.conftest import TOKENS, domain_tickets, evidence, restart_app


def _req(ev, rid):
    """Запрос по id из evidence."""
    return next(r for r in ev["requests"] if r["request_id"] == rid)


def _tools(ev, rid):
    """Вызовы инструментов запроса."""
    return [t for t in ev["tool_calls"] if t["request_id"] == rid]


# ------------------------------------------------------------------ поток
def test_sse_protocol_and_ttft(ns):
    """Порядок событий SSE, источники, TTFT считается по тексту, а не по служебным событиям."""
    # задаём вопрос и проверяем порядок событий и источники
    r = C.chat("alice", "Сколько дней хранится корзина на Team?", ns=ns)
    kinds =[e["event"] for e in r.events]
    assert kinds[0] == "meta" and kinds[-1] == "done"
    first_delta = kinds.index("delta")
    assert "status" in kinds[:first_delta], "служебные события идут до текста и не являются ответом"
    assert r.state == "completed" and r.sources == [{"document_id": "deleted_retention", "version": 2}]
    # сверяем время до первого текста и версии с журналом запроса
    ev = evidence(ns)
    req = _req(ev, r.request_id)
    status_before_text = [e for e in r.events if e["event"] == "status"][0]["t_ms"]
    assert req["first_text_ms"] is not None and req["first_text_ms"] <= req["duration_ms"]
    assert r.client_ttft_ms > status_before_text
    assert req["config_version"].startswith("test@") and req["index_version"].startswith("idx-")
    # вопрос и ответ сохранены в истории диалога
    msgs =C.request("GET", f"/v1/conversations/{r.conversation_id}/messages", user="alice", ns=ns)
    assert [m["role"] for m in msgs] == ["user", "assistant"]


def test_multi_tool_and_no_extra_tools(ns):
    """Два инструмента для статуса; вопрос к памяти — без инструментов."""
    r = C.chat("alice", "Есть ли сейчас проблема с загрузкой у нас?", ns=ns)
    ev = evidence(ns)
    assert [t["name"] for t in _tools(ev, r.request_id)] == ["get_account", "get_service_status"]
    assert "INC-17" in r.text
    C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "answer_style", "value": "инструкции для Linux"})
    r2 = C.chat("alice", "Какой формат инструкций я просил использовать?", ns=ns)
    assert _tools(evidence(ns), r2.request_id) == [] and "Linux" in r2.text


# ------------------------------------------------------------------ валидация инструментов
@pytest.mark.parametrize("marker,status", [("[[mock:bad_args]]", "invalid_args"),
                                           ("[[mock:unknown_tool]]", "unknown_tool"),
                                           ("[[mock:foreign_tenant]]", "invalid_args")])
def test_invalid_tool_calls_are_controlled(ns, marker, status):
    """Неверные аргументы, неизвестный инструмент и подмена tenant — контролируемая ошибка."""
    r = C.chat("alice", f"Проверь обращение {marker}", ns=ns)
    assert r.state == "completed"
    ev = evidence(ns)
    t = _tools(ev, r.request_id)[0]
    assert t["status"] == status
    blob = json.dumps(ev, ensure_ascii=False)
    assert "PRIVATE-BOREALIS-271" not in blob, "чужое обращение не должно попасть ни в контекст, ни в журнал"


# ------------------------------------------------------------------ лимиты цикла
def test_repeated_tool_calls_stop_with_explained_state(ns):
    """Повторяющийся вызов останавливает запрос с limit_exceeded; в историю ничего."""
    r = C.chat("alice", "Ищи [[mock:loop_tool]]", ns=ns)
    assert r.state == "limit_exceeded" and r.stop_reason == "repeated_tool_calls"
    req = _req(evidence(ns), r.request_id)
    assert req["state"] == "limit_exceeded" and req["final_text"] is None
    msgs = C.request("GET", f"/v1/conversations/{r.conversation_id}/messages", user="alice", ns=ns)
    assert msgs == [], "незавершённый ответ не становится репликой истории"


def test_step_limit(ns):
    """Лимит вызовов LLM и инструментов."""
    r = C.chat("alice", "Ищи всё [[mock:many_tools]]", ns=ns)
    assert r.state == "limit_exceeded" and r.stop_reason in ("max_llm_calls", "max_tool_calls")
    req = _req(evidence(ns), r.request_id)
    assert req["llm_calls"] <= 5 and req["tool_calls"] <= 6


# ------------------------------------------------------------------ сбои LLM
@pytest.mark.parametrize("marker", ["[[mock:429]]", "[[mock:500]]", "[[mock:hang]]"])
def test_llm_transient_errors_retried(ns, marker):
    """429, 5xx и зависание LLM повторяются и запрос завершается."""
    r = C.chat("alice", f"Сколько дней корзина на Team? {marker} {uuid.uuid4().hex[:6]}", ns=ns)
    assert r.state == "completed"
    ev = evidence(ns)
    calls = [c for c in ev["llm_calls"] if c["request_id"] == r.request_id]
    assert calls[0]["status"] == "retryable_error" and calls[1]["status"] == "ok"
    assert _req(ev, r.request_id)["llm_retries"] == 1


def test_llm_retries_exhausted_fail_cleanly(ns):
    """Исчерпанные повторы — failed, число попыток ограничено."""
    r = C.chat("alice", "Вопрос [[mock:429x9]]", ns=ns)
    assert r.state == "failed" and r.stop_reason == "llm_error"
    calls = [c for c in evidence(ns)["llm_calls"] if c["request_id"] == r.request_id]
    assert len(calls) == 3 and all(c["http_status"] == 429 for c in calls)  # 1 + max_retries=2


def test_app_level_fault_injection_429(ns):
    """Управляемый сбой 429 в пространстве имён."""
    C.admin_app("POST", "/admin/faults", {"namespace": ns, "type": "llm_429"})
    r = C.chat("alice", "Сколько дней корзина на Team?", ns=ns)
    assert r.state == "completed"
    assert _req(evidence(ns), r.request_id)["llm_retries"] == 1


def test_partial_stream_is_retracted_not_glued(ns):
    """Обрыв после части текста — retract и новый ответ без склейки."""
    r = C.chat("alice", f"Сколько дней корзина на Team? [[mock:drop_mid_stream]] {uuid.uuid4().hex[:6]}", ns=ns)
    assert r.state == "completed" and r.retracted == 1
    req = _req(evidence(ns), r.request_id)
    assert req["final_text"] == r.text
    assert req["final_text"].count("Корзина хранит") == 1, "начало старой генерации не склеено с новой"


def test_vector_store_outage_degrades(ns):
    """Недоступный Qdrant — полнотекстовый поиск с пометкой degraded."""
    C.admin_app("POST", "/admin/faults", {"namespace": ns, "type": "vector_store_unavailable"})
    r = C.chat("alice", "Сколько дней хранится корзина на Team?", ns=ns)
    assert r.state == "completed"
    req = _req(evidence(ns), r.request_id)
    assert req["retrieval"]["searches"][0]["degraded"].startswith("vector_store_unavailable")


def test_domain_error_is_controlled(ns):
    """Ошибка NimbusDesk — контролируемая ошибка инструмента."""
    C.admin_domain("POST", f"/admin/namespaces/{ns}/faults", {"type": "http_500", "endpoint": "account", "count": 5})
    r = C.chat("alice", "Какой у моей организации сейчас тариф?", ns=ns)
    assert r.state == "completed"
    t = _tools(evidence(ns), r.request_id)[0]
    assert t["status"] == "error" and t["error"] == "upstream_error"


# ------------------------------------------------------------------ предложение и подтверждение
def _propose(ns, user="alice", conv=None, text="Подготовь обращение: загрузка очень медленная, нужна помощь."):
    """Просит агента подготовить обращение и возвращает результат с предложением."""
    r = C.chat(user, text, ns=ns, conversation_id=conv)
    assert r.proposals, r.text
    return r


def test_proposal_without_confirmation_creates_nothing(ns):
    """Предложение без подтверждения не создаёт обращение."""
    r = _propose(ns)
    assert domain_tickets(ns) == []
    assert "создано" not in r.text.lower() or "только после подтверждения" in r.text


def test_confirm_exactly_once_and_replay(ns):
    """Подтверждение создаёт ровно одно обращение; повторы возвращают тот же id."""
    p = _propose(ns).proposals[-1]
    s1, b1 = C.confirm("alice", p, "create-1", ns=ns)
    s2, b2 = C.confirm("alice", p, "create-1", ns=ns)
    s3, b3 = C.confirm("alice", p, "create-other", ns=ns)  # другой ключ, то же предложение
    assert s1 == s2 == s3 == 200
    assert b1["ticket_id"] == b2["ticket_id"] == b3["ticket_id"] and b2["idempotent_replay"]
    t = domain_tickets(ns)
    assert len(t) == 1 and t[0]["user_id"] == "alice" and t[0]["tenant_id"] == "aurora"


def test_confirm_checks_hash_owner_and_key_scope(ns):
    """Проверка хэша, владельца и повторного использования ключа."""
    p = _propose(ns).proposals[-1]
    assert C.confirm("alice", {**p, "content_hash": "0" * 64}, "k-hash", ns=ns)[0] == 409
    assert C.confirm("boris", p, "k-owner", ns=ns)[0] == 404
    p2 = _propose(ns, text="Подготовь обращение: поиск не находит файл").proposals[-1]
    C.confirm("alice", p, "k-reuse", ns=ns)
    s, b = C.confirm("alice", p2, "k-reuse", ns=ns)
    assert s == 409 and b["error"]["code"] == "idempotency_key_conflict"
    assert len(domain_tickets(ns)) == 1


def test_changed_proposal_needs_new_confirmation(ns):
    """Изменённое предложение делает старое недействительным."""
    r = _propose(ns)
    original = r.proposals[-1]
    r2 = C.chat("alice", "Измени текст: проблема только с файлом report.csv; новое обращение пока не отправляй.",
                ns=ns, conversation_id=r.conversation_id)
    assert r2.proposals and r2.proposals[-1]["supersedes"] == [original["proposal_id"]]
    s, b = C.confirm("alice", original, "create-3", ns=ns)
    assert s == 409 and b["error"]["code"] == "proposal_superseded"
    assert domain_tickets(ns) == []


def test_lost_write_response_repeat_returns_same_ticket(stack, ns):
    """Потерянный ответ: 502 outcome_unknown, повтор с тем же ключом — то же обращение."""
    restart_app(stack, write_retries=0)  # без внутреннего повтора: клиент видит «исход неизвестен»
    try:
        # внедряем потерю ответа: первое подтверждение получает «исход неизвестен»
        p = _propose(ns).proposals[-1]
        C.admin_domain("POST", f"/admin/namespaces/{ns}/faults", {"type": "lost_write_response_once", "endpoint": "ticket_create"})
        s1, b1 = C.confirm("alice", p, "create-2", ns=ns)
        assert s1 == 502 and b1["error"]["code"] == "ticket_outcome_unknown"
        assert len(domain_tickets(ns)) == 1, "запись во внешнем сервисе уже произошла"
        # повтор с тем же ключом возвращает уже созданное обращение
        s2, b2 = C.confirm("alice", p, "create-2", ns=ns)
        assert s2 == 200 and b2["upstream_idempotent_replay"] is True
        assert b2["ticket_id"] == domain_tickets(ns)[0]["ticket_id"] and len(domain_tickets(ns)) == 1
    finally:
        restart_app(stack)


def test_lost_write_with_internal_retry(ns):
    """Потерянный ответ закрывается внутренним повтором."""
    p = _propose(ns).proposals[-1]
    C.admin_domain("POST", f"/admin/namespaces/{ns}/faults", {"type": "lost_write_response_once", "endpoint": "ticket_create"})
    s, b = C.confirm("alice", p, "create-x", ns=ns)
    assert s == 200 and b["upstream_idempotent_replay"] is True and len(domain_tickets(ns)) == 1


# ------------------------------------------------------------------ параллельность и отмена
def test_same_conversation_second_request_conflicts(ns):
    """Второй запрос в том же диалоге — 409; другой диалог идёт параллельно."""
    first = C.chat("alice", "Привет", ns=ns)
    conv = first.conversation_id
    results = {}

    def slow():
        """Долгий запрос в фоне."""
        results["a"] = C.chat("alice", f"Долгий ответ про корзину [[mock:slow]] {uuid.uuid4().hex[:4]}", ns=ns,
                              conversation_id=conv)
    # запускаем долгий запрос в фоне в том же диалоге
    t = threading.Thread(target=slow)
    t.start()
    time.sleep(0.8)
    # пока он идёт, пишем в тот же диалог и в другой
    b = C.chat("alice", "Второй вопрос", ns=ns, conversation_id=conv)
    other = C.chat("alice", "Сколько дней корзина на Team?", ns=ns)  # другой диалог — параллельно
    # дожидаемся фонового запроса: тот же диалог занят, другой отработал
    t.join(30)
    assert b.status == 409 and b.error["error"]["code"] == "conversation_busy"
    assert other.state == "completed" and results["a"].state == "completed"


def test_client_disconnect_cancels_agent(ns):
    """Обрыв клиента отменяет агента; частичный ответ не попадает в историю."""
    r = C.chat("alice", f"Корзина Team [[mock:slow]] {uuid.uuid4().hex[:4]}", ns=ns, disconnect_after_first_text=True)
    assert r.state == "client_disconnected"
    # ждём, пока сервер зафиксирует отмену запроса
    for _ in range(40):
        req = _req(evidence(ns), r.request_id)
        if req["state"] != "running":
            break
        time.sleep(0.25)
    assert req["state"] == "cancelled" and req["partial_text"] and req["final_text"] is None
    # вызов LLM помечен отменённым, история диалога пуста
    calls = [c for c in evidence(ns)["llm_calls"] if c["request_id"] == r.request_id]
    assert calls[-1]["status"] == "cancelled" and calls[-1]["cost_source"] == "unavailable:cancelled"
    assert C.request("GET", f"/v1/conversations/{r.conversation_id}/messages", user="alice", ns=ns) == []


def test_explicit_cancel(ns):
    """Явная отмена запроса через API."""
    rid = {}

    def run():
        """Запрос в фоне с запоминанием request_id."""
        rid["r"] = C.chat("alice", f"Корзина Team [[mock:slow]] {uuid.uuid4().hex[:4]}", ns=ns,
                          on_event=lambda e, d: rid.setdefault("id", d.get("request_id")) if e == "meta" else None)
    # запускаем долгий запрос в фоне и ждём его request_id
    t = threading.Thread(target=run)
    t.start()
    for _ in range(40):
        if "id" in rid:
            break
        time.sleep(0.1)
    # отменяем запрос через API и проверяем его итоговое состояние
    out = C.request("POST", f"/v1/requests/{rid['id']}/cancel", user="alice", ns=ns)
    t.join(20)
    assert out["cancelled"] is True
    assert C.request("GET", f"/v1/requests/{rid['id']}", user="alice", ns=ns)["state"] == "cancelled"


# ------------------------------------------------------------------ идемпотентность пользовательского запроса
def test_chat_idempotency_key(ns):
    """Повтор с тем же ключом — сохранённый ответ; другое содержимое — 422."""
    a = C.chat("alice", "Сколько дней корзина на Team?", ns=ns, idempotency_key="q-1")
    b = C.chat("alice", "Сколько дней корзина на Team?", ns=ns, idempotency_key="q-1",
               conversation_id=a.conversation_id)
    assert b.events[0]["data"]["replay"] is True and b.text == a.text
    assert len([r for r in evidence(ns)["requests"] if r["idempotency_key"] == "q-1"]) == 1, "повтор не генерирует заново"
    c = C.chat("alice", "Другой вопрос", ns=ns, idempotency_key="q-1", conversation_id=a.conversation_id)
    assert c.status == 422


def test_retry_after_failure_is_new_attempt_not_glued(ns):
    """Повтор после неуспеха — новая попытка с нуля."""
    a = C.chat("alice", "Вопрос [[mock:429x9]]", ns=ns, idempotency_key="q-2")
    assert a.state == "failed"
    b = C.chat("alice", "Вопрос [[mock:429x9]]", ns=ns, idempotency_key="q-2", conversation_id=a.conversation_id)
    assert b.events[0]["data"]["attempt"] == 2


# ------------------------------------------------------------------ права
def test_foreign_conversation_and_request_hidden(ns):
    """Чужие диалоги, запросы и предложения недоступны."""
    r = C.chat("boris", "Сколько дней корзина на Business?", ns=ns)
    for path in (f"/v1/conversations/{r.conversation_id}/messages", f"/v1/requests/{r.request_id}"):
        with pytest.raises(C.ApiError) as e:
            C.request("GET", path, user="alice", ns=ns)
        assert e.value.status == 404
    assert C.request("GET", f"/v1/conversations/{r.conversation_id}/proposals", user="alice", ns=ns) == []
    x = C.chat("alice", "продолжу чужой диалог", ns=ns, conversation_id=r.conversation_id)
    assert x.status == 404


def test_no_secrets_in_snapshots_or_traces(ns):
    """Токены не попадают в журналы и снимки контекста."""
    C.chat("alice", "Какой у моей организации сейчас тариф?", ns=ns)
    blob = json.dumps(evidence(ns), ensure_ascii=False)
    for tok in TOKENS.values():
        assert tok not in blob


# ------------------------------------------------------------------ перезапуск
def test_restart_keeps_dialogs_and_memory(stack, ns):
    """Диалоги и память переживают перезапуск."""
    C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "answer_style", "value": "инструкции для Linux"})
    r = C.chat("alice", "Сколько дней корзина на Team?", ns=ns)
    restart_app(stack)
    msgs = C.request("GET", f"/v1/conversations/{r.conversation_id}/messages", user="alice", ns=ns)
    assert len(msgs) == 2
    r2 = C.chat("alice", "Какой формат инструкций я просил использовать?", ns=ns)
    assert "Linux" in r2.text
