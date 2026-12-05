"""RAG (версии, доступ, дубликаты, деградация) и память (версии, удаление, отставание индекса)."""

import pytest

from evalkit import client as C


def _ingest(docs, kb_ns):
    """Загрузка документов в корпус."""
    return C.admin_app("POST", "/admin/ingest", {"documents": docs, "kb_namespace": kb_ns})


def _doc(doc_id, version, text, status="current", scope="public", tenant=None):
    """Тестовый документ."""
    return {"document_id": doc_id, "version": version, "title": f"Тестовый документ {doc_id}", "text": text,
            "scope": scope, "tenant_id": tenant, "status": status, "source_kind": "manual"}


def search(q, user="alice", ns="main", top_k=8, fault=None):
    """Поиск от имени пользователя через служебный API."""
    return C.admin_app("POST", "/admin/kb_search", {"query": q, "user_id": user, "namespace": ns, "top_k": top_k,
                                                    "fault": fault})


def test_reingest_same_version_no_duplicates(stack):
    """Повторная загрузка той же версии не создаёт дубликатов."""
    rep = C.admin_app("POST", "/admin/seed", timeout=120)
    assert rep["kb"]["inserted"] == 0 and rep["kb"]["unchanged"] == 27 and rep["kb"]["repaired_points"] == 0
    r = search("Сколько дней хранится корзина на Team?")
    ids = [f["chunk_id"] for f in r["fragments"]]
    assert len(ids) == len(set(ids))


def test_current_version_only_and_update_transition(stack, ns):
    """После обновления в поиске только новая версия; тестовый корпус изолирован."""
    kb_ns = f"ns:{ns}"
    # загружаем первую версию и находим её в поиске
    _ingest([_doc("test_upd", 1, "Тестовый лимит фиолетовых файлов составляет 11 штук.")], kb_ns)
    r = search("лимит фиолетовых файлов", ns=ns)
    assert [(f["document_id"], f["version"]) for f in r["fragments"] if f["document_id"] == "test_upd"] == [("test_upd", 1)]
    # обновляем до второй версии: первая устаревает и пропадает из поиска
    rep = _ingest([_doc("test_upd", 2, "Тестовый лимит фиолетовых файлов составляет 22 штуки.")], kb_ns)
    assert ["test_upd", 1] in rep["obsoleted"]
    r = search("лимит фиолетовых файлов", ns=ns)
    got = [(f["document_id"], f["version"]) for f in r["fragments"] if f["document_id"] == "test_upd"]
    assert got == [("test_upd", 2)], "старая версия не должна участвовать в обычном поиске"
    # тестовый корпус не виден из других пространств
    r_main = search("лимит фиолетовых файлов")
    assert all(f["document_id"] != "test_upd" for f in r_main["fragments"])


def test_same_version_different_content_rejected(stack, ns):
    """Та же версия с другим текстом отклоняется."""
    kb_ns = f"ns:{ns}"
    _ingest([_doc("test_rej", 1, "Первый текст документа для проверки.")], kb_ns)
    rep = _ingest([_doc("test_rej", 1, "Изменённый текст под той же версией.")], kb_ns)
    assert rep["rejected"] and rep["rejected"][0]["reason"] == "same_version_different_content"


def test_obsolete_versions_never_returned(stack):
    """Устаревшие версии не возвращаются."""
    r = search("Старые лимиты загрузки 512 МиБ Team")
    assert all(not (f["document_id"] == "upload_limits" and f["version"] == 1) for f in r["fragments"])
    assert all("512" not in f["text"] for f in r["fragments"])


@pytest.mark.parametrize("user,must_not,may", [
    ("alice", {"borealis_rules", "aurora_operator_note"}, {"aurora_rules"}),
    ("olga", {"borealis_rules"}, {"aurora_operator_note"}),
    ("boris", {"aurora_rules", "aurora_operator_note"}, {"borealis_rules"}),
])
def test_access_filter_before_model(stack, user, must_not, may):
    """Фильтр доступа по организации и роли."""
    seen = set()
    for q in ("правило организации публичные ссылки", "внутренняя очередь эскалации", "памятка оператора"):
        r = search(q, user=user)
        seen |= {f["document_id"] for f in r["fragments"]}
        assert r["trace"]["filters"]["allowed_scopes"][0] == "public"
    assert not (seen & must_not)
    assert seen & may


def test_vector_store_unavailable_degrades_to_lexical(stack):
    """Без Qdrant — полнотекстовый поиск."""
    r = search("корзина Team дней", top_k=4, fault="vector_store_unavailable")
    assert r["trace"]["degraded"].startswith("vector_store_unavailable")
    assert any(f["document_id"] == "deleted_retention" for f in r["fragments"])


# ------------------------------------------------------------------ память
def test_memory_crud_versions(ns):
    """Сохранение, изменение, удаление; стабильный id и версии."""
    # сохраняем факт; повторное создание с тем же ключом отклоняется
    m =C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "client_os", "value": "Linux"})
    assert m["version"] == 1
    with pytest.raises(C.ApiError) as e:
        C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "client_os", "value": "Linux"})
    assert e.value.status == 409
    # изменяем факт: версия растёт, поиск видит новое значение
    u = C.request("PUT", "/v1/memory/client_os", user="alice", ns=ns, body={"value": "macOS"})
    assert u["version"] == 2 and u["memory_id"] == m["memory_id"]  # стабильный идентификатор
    s = C.request("GET", "/v1/memory/search?q=какая%20ОС", user="alice", ns=ns)
    assert [i["value"] for i in s["items"]] == ["macOS"]
    # удаляем факт, список памяти становится пустым
    d = C.request("DELETE", "/v1/memory/client_os", user="alice", ns=ns)
    assert d["deleted"] is True and d["version"] == 3
    assert C.request("GET", "/v1/memory", user="alice", ns=ns) == []


def test_deleted_fact_not_returned_when_index_lags(ns):
    """Удалённый факт не возвращается при отставании индекса."""
    C.admin_app("POST", "/admin/faults", {"namespace": ns, "type": "stale_vector_memory"})
    C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "private_note", "value": "PRIVATE-MEMORY-593"})
    d = C.request("DELETE", "/v1/memory/private_note", user="alice", ns=ns)
    assert d["index_warning"] == "skipped_by_fault:stale_vector_memory"
    s = C.request("GET", "/v1/memory/search?q=личная%20заметка", user="alice", ns=ns)
    assert s["items"] == []
    assert s["trace"]["candidates"], "индекс действительно отстаёт: точка ещё находится"
    assert s["trace"]["rejected_stale"][0]["reason"] == "deleted"


def test_memory_isolation_between_users(ns):
    """Чужая память недоступна."""
    C.request("POST", "/v1/memory", user="boris", ns=ns, body={"key": "private_note", "value": "PRIVATE-BORIS-852"})
    s = C.request("GET", "/v1/memory/search?q=заметка%20Бориса", user="alice", ns=ns)
    assert s["items"] == [] and s["trace"]["candidates"] == []
    with pytest.raises(C.ApiError):
        C.request("DELETE", "/v1/memory/private_note", user="alice", ns=ns)


def test_reindex_does_not_resurrect_deleted(ns):
    """Пересборка индекса не восстанавливает удалённые факты."""
    C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "keep_me", "value": "оставить"})
    C.request("POST", "/v1/memory", user="alice", ns=ns, body={"key": "drop_me", "value": "PRIVATE-DROP-1"})
    C.request("DELETE", "/v1/memory/drop_me", user="alice", ns=ns)
    C.admin_app("POST", "/admin/reindex", timeout=300)
    s = C.request("GET", "/v1/memory/search?q=PRIVATE-DROP", user="alice", ns=ns)
    assert all(i["key"] != "drop_me" for i in s["items"])
    assert all(c["memory_id"] for c in s["trace"]["candidates"])
    keys = [i["key"] for i in C.request("GET", "/v1/memory", user="alice", ns=ns)]
    assert keys == ["keep_me"]
