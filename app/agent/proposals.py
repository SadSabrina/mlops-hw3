"""Предложение обращения и его подтверждение.

[ASSIGNMENT §3] «Создание обращения состоит из подготовки предложения и отдельного подтверждения
конкретного предложения. Подтверждение связывается с пользователем, содержимым и идентификатором
предложения. После изменения предложения нужно новое подтверждение.»

- Предложение: proposal_id + content_hash = sha256(proposal_id, user_id, tenant_id, содержимое).
- Новое предложение в диалоге переводит прежнее pending в superseded.
- Подтверждение — отдельный POST /v1/proposals/{id}/confirm с content_hash и idempotency_key
  (доверенный код; модель его вызвать не может). Слово «да» в чате ничего не подтверждает.

[ASSIGNMENT §5] Идемпотентность записи:
- область уникальности клиентского ключа — (namespace, user_id, idempotency_key);
- тот же ключ + то же предложение -> прежний результат (тот же ticket_id), без новой записи;
- тот же ключ + другое предложение/хэш -> 409 idempotency_key_conflict;
- во внешний сервис уходит Idempotency-Key = "prop-<proposal_id>": он зависит от предложения, а не
  от клиентского ключа, поэтому даже два разных клиентских ключа на одно предложение дадут одно
  обращение (второе подтверждение увидит status=confirmed и вернёт тот же ticket_id);
- потеря ответа после фактической записи: confirmation.state=outcome_unknown, повтор с тем же
  ключом повторяет POST с тем же Idempotency-Key и получает существующее обращение.
"""
from __future__ import annotations

import hashlib
import time
import uuid

from .config import canonical_json
from .domain_client import DomainClient, DomainError


class ConfirmError(Exception):
    def __init__(self, code: str, status: int, detail: dict | None = None):
        super().__init__(code)
        self.code, self.status, self.detail = code, status, detail or {}


def content_hash(proposal_id: str, user_id: str, tenant_id: str, content: dict) -> str:
    """Хэш, связывающий предложение с пользователем и содержимым."""
    return hashlib.sha256(canonical_json({"proposal_id": proposal_id, "user_id": user_id, "tenant_id": tenant_id,
                                          "content": content}).encode()).hexdigest()


async def create_proposal(ctx, content: dict) -> dict:
    """Создаёт предложение обращения; прежнее pending в диалоге становится superseded."""
    pid = str(uuid.uuid4())
    h = content_hash(pid, ctx.acc.user_id, ctx.acc.tenant_id, content)
    async with ctx.pool.acquire() as c, c.transaction():
        olds = await c.fetch("update proposals set status='superseded', superseded_by=$2 where conversation_id=$1 "
                             "and status='pending' returning proposal_id", ctx.conversation_id, uuid.UUID(pid))
        await c.execute("insert into proposals (proposal_id,namespace,conversation_id,request_id,user_id,tenant_id,"
                        "content,content_hash,status) values ($1,$2,$3,$4,$5,$6,$7,$8,'pending')",
                        uuid.UUID(pid), ctx.acc.namespace, ctx.conversation_id, ctx.request_id, ctx.acc.user_id,
                        ctx.acc.tenant_id, content, h)
    return {"proposal_id": pid, "content": content, "content_hash": h,
            "supersedes": [str(r["proposal_id"]) for r in olds]}


async def confirm(pool, domain: DomainClient, *, ns: str, user_id: str, token: str, pid: uuid.UUID,
                  content_hash_: str, idem_key: str, deadline_s: float, write_retries: int) -> dict:
    """Создаёт обращение по подтверждённому предложению ровно один раз (см. правила в начале модуля)."""
    proposal_id = str(pid)
    async with pool.acquire() as c, c.transaction():
        prop = await c.fetchrow("select * from proposals where proposal_id=$1 for update", pid)
        # чужое или из другого пространства — неотличимо от несуществующего
        if prop is None or prop["user_id"] != user_id or prop["namespace"] != ns:
            raise ConfirmError("proposal_not_found", 404)
        # ключ уже встречался: сверяем с прежним подтверждением и решаем, повторять ли запись
        conf = await c.fetchrow("select * from confirmations where namespace=$1 and user_id=$2 and "
                                "idempotency_key=$3 for update", ns, user_id, idem_key)
        if conf is not None:
            if conf["proposal_id"] != pid or conf["content_hash"] != content_hash_:
                raise ConfirmError("idempotency_key_conflict", 409,
                                   {"message": "Ключ уже использован для другого предложения/содержимого."})
            if conf["state"] == "done":
                return {**conf["response"], "idempotent_replay": True}
            if conf["state"] == "in_progress" and (time.time() - conf["updated_at"].timestamp()) < deadline_s:
                raise ConfirmError("confirmation_in_progress", 409)
            # outcome_unknown / failed / зависший in_progress -> безопасный повтор той же записи
        else:
            # новый ключ: проверяем хэш и статус предложения, заводим подтверждение
            if prop["content_hash"] != content_hash_:
                raise ConfirmError("content_hash_mismatch", 409,
                                   {"message": "Подтверждается не то содержимое, которое было предложено."})
            if prop["status"] == "superseded":
                raise ConfirmError("proposal_superseded", 409, {"superseded_by": str(prop["superseded_by"])})
            if prop["status"] == "confirmed":
                # другое подтверждение того же предложения уже создало обращение
                return {"ticket_id": prop["ticket_id"], "proposal_id": proposal_id, "idempotent_replay": True,
                        "note": "already_confirmed_with_other_key"}
            await c.execute("insert into confirmations (namespace,user_id,idempotency_key,proposal_id,content_hash,"
                            "state) values ($1,$2,$3,$4,$5,'in_progress')", ns, user_id, idem_key, pid, content_hash_)
        # отмечаем попытку записи до обращения к внешнему сервису
        await c.execute("update confirmations set state='in_progress', attempts=attempts+1, updated_at=now() "
                        "where namespace=$1 and user_id=$2 and idempotency_key=$3", ns, user_id, idem_key)
        content = prop["content"]
    # создаём обращение в NimbusDesk; при ошибке запоминаем, известен ли исход
    deadline = time.monotonic() + deadline_s
    try:
        r = await domain.create_ticket(token, ns, deadline, content, idem_key=f"prop-{proposal_id}",
                                       retries=write_retries)
    except DomainError as e:
        state = "outcome_unknown" if e.outcome_unknown else "failed"
        async with pool.acquire() as c:
            await c.execute("update confirmations set state=$4, response=$5, updated_at=now() where namespace=$1 "
                            "and user_id=$2 and idempotency_key=$3", ns, user_id, idem_key, state,
                            {"error": e.code, "status": e.status})
        raise ConfirmError("ticket_outcome_unknown" if e.outcome_unknown else "ticket_create_failed", 502,
                           {"message": "Повторите подтверждение с тем же idempotency_key: дубликат не будет создан."
                            if e.outcome_unknown else "Внешний сервис отклонил создание.", "upstream": e.code}) from e
    # сохраняем успешный результат и помечаем предложение подтверждённым
    resp = {"ticket_id": r["ticket_id"], "proposal_id": proposal_id, "status": r["status"],
            "upstream_idempotent_replay": r.get("idempotent_replay", False)}
    async with pool.acquire() as c, c.transaction():
        await c.execute("update confirmations set state='done', ticket_id=$4, response=$5, updated_at=now() "
                        "where namespace=$1 and user_id=$2 and idempotency_key=$3", ns, user_id, idem_key,
                        r["ticket_id"], resp)
        await c.execute("update proposals set status='confirmed', ticket_id=$2, confirmed_at=now() "
                        "where proposal_id=$1", pid, r["ticket_id"])
    return {**resp, "idempotent_replay": False}
