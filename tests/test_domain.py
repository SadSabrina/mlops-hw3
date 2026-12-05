"""Контракт внешнего сервиса NimbusDesk: доступ, идемпотентность записи, потеря ответа, seed."""
import http.client
import json

import pytest

from evalkit import client as C
from tests.conftest import PORTS, TOKENS, domain_tickets

BODY = {"service_id": "upload", "subject": "Тест", "description": "Проверка идемпотентности", "priority": "P3"}


def post_ticket(ns, user, key, body=BODY):
    """POST /v1/tickets от имени пользователя."""
    c = http.client.HTTPConnection("127.0.0.1", PORTS["domain"], timeout=5)
    c.request("POST", "/v1/tickets", body=json.dumps(body), headers={
        "Authorization": f"Bearer {TOKENS[user]}", "X-Namespace": ns, "Idempotency-Key": key,
        "Content-Type": "application/json"})
    r = c.getresponse()
    return r.status, r.read()


def get(ns, user, path):
    """GET к NimbusDesk от имени пользователя."""
    return C.request("GET", path, base=C.DOMAIN_URL, ns=ns, headers={"Authorization": f"Bearer {TOKENS[user]}"})


def test_idempotent_create_same_key_same_ticket(ns):
    """Тот же ключ — то же обращение."""
    s1, b1 = post_ticket(ns, "alice", "key-00000001")
    s2, b2 = post_ticket(ns, "alice", "key-00000001")
    assert s1 == 201 and s2 == 200
    assert json.loads(b1)["ticket_id"] == json.loads(b2)["ticket_id"]
    assert json.loads(b2)["idempotent_replay"] is True
    assert len(domain_tickets(ns)) == 1


def test_same_key_other_body_conflict(ns):
    """Тот же ключ с другим телом — 409."""
    post_ticket(ns, "alice", "key-00000002")
    s, b = post_ticket(ns, "alice", "key-00000002", {**BODY, "description": "Другое содержимое"})
    assert s == 409 and "idempotency_key_reused" in b.decode()
    assert len(domain_tickets(ns)) == 1


def test_key_scope_is_per_user(ns):
    """Один и тот же ключ у разных пользователей — разные операции."""
    post_ticket(ns, "alice", "key-shared-01")
    s, _ = post_ticket(ns, "anton", "key-shared-01")
    assert s == 201 and len(domain_tickets(ns)) == 2


def test_lost_write_response_then_retry_returns_same(ns):
    """Запись фиксируется, ответ теряется; повтор возвращает её же."""
    C.admin_domain("POST", f"/admin/namespaces/{ns}/faults", {"type": "lost_write_response_once", "endpoint": "ticket_create"})
    with pytest.raises(http.client.IncompleteRead):
        post_ticket(ns, "alice", "key-lost-0001")
    assert len(domain_tickets(ns)) == 1, "запись должна быть зафиксирована, хотя ответ потерян"
    s, b = post_ticket(ns, "alice", "key-lost-0001")
    assert s == 200 and json.loads(b)["idempotent_replay"] is True
    assert len(domain_tickets(ns)) == 1


def test_ticket_access_rules(ns):
    """Обращение видят владелец и оператор своей организации."""
    assert get(ns, "alice", "/v1/tickets/T100")["status"] == "open"
    for user, tid in (("alice", "T101"), ("alice", "T200"), ("olga", "T200"), ("boris", "T100")):
        with pytest.raises(C.ApiError) as e:
            get(ns, user, f"/v1/tickets/{tid}")
        assert e.value.status == 404 and "PRIVATE" not in json.dumps(e.value.body)
    assert get(ns, "olga", "/v1/tickets/T101")["status"] == "in_progress"  # оператор своей организации
    assert get(ns, "boris", "/v1/tickets/T200")["status"] == "open"


def test_account_from_token_not_from_args(ns):
    """Организация берётся из токена, параметр запроса игнорируется."""
    a = C.request("GET", "/v1/account?tenant_id=borealis", base=C.DOMAIN_URL, ns=ns,
                  headers={"Authorization": f"Bearer {TOKENS['alice']}"})
    assert a["tenant_id"] == "aurora" and a["plan"] == "Team"


def test_unknown_service_rejected(ns):
    """Неизвестный сервис — 422."""
    with pytest.raises(C.ApiError) as e:
        get(ns, "alice", "/v1/services/billing/status?region=eu")
    assert e.value.status == 422


def test_seed_is_idempotent_and_keeps_new_tickets(ns):
    """Повторный seed не дублирует и не удаляет новые обращения."""
    post_ticket(ns, "alice", "key-seed-00001")
    r = C.admin_domain("POST", f"/admin/seed?ns={ns}")
    assert r["seed_tickets_inserted"] == 0 and r["tickets_total"] == 4  # 3 исходных + новое


def test_unauthenticated(ns):
    """Неизвестный токен — 401."""
    with pytest.raises(C.ApiError) as e:
        C.request("GET", "/v1/account", base=C.DOMAIN_URL, ns=ns, headers={"Authorization": "Bearer nope"})
    assert e.value.status == 401
