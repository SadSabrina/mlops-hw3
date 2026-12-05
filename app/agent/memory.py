"""Долговременная память пользователя.

[ASSIGNMENT §4] Источник истины — таблица memories в PostgreSQL (владелец, стабильный
memory_id, version, deleted). Qdrant хранит производный индекс: одна точка на (memory_id, version).

Актуальность найденной записи: векторный кандидат (memory_id, version) принимается, только если
в PostgreSQL та же запись существует, не удалена и её version совпадает с версией точки.
Поэтому удалённый или заменённый факт не попадает в контекст, даже если индекс отстаёт
(сбой stale_vector_memory имитирует именно это: удаление не доходит до Qdrant).

Пишет память только доверенный код по явной команде клиента (API /v1/memory). У модели нет
инструмента записи памяти, поэтому текст документа не может «записать согласие» (NOTE-997).
"""

from __future__ import annotations

import time
import uuid

from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

from .kb import Embedder, point_id


class MemoryError_(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code, self.status = code, status


class MemoryStore:
    def __init__(
        self, pool, qdrant: AsyncQdrantClient, embedder: Embedder, collection: str
    ):
        self.pool, self.qdrant, self.embedder, self.collection = (
            pool,
            qdrant,
            embedder,
            collection,
        )

    async def ensure_collection(self):
        """Создаёт коллекцию памяти и индексы полей, если их нет."""
        if not await self.qdrant.collection_exists(self.collection):
            await self.qdrant.create_collection(
                self.collection,
                vectors_config=qm.VectorParams(
                    size=self.embedder.dim, distance=qm.Distance.COSINE
                ),
            )
            for f in ("owner_user_id", "namespace", "memory_id"):
                await self.qdrant.create_payload_index(
                    self.collection, f, qm.PayloadSchemaType.KEYWORD
                )

    @staticmethod
    def _text(key: str, value: str) -> str:
        """Текст факта для эмбеддинга."""
        return f"{key.replace('_', ' ')}: {value}"

    async def _index(self, row) -> str | None:
        """Индексирует версию; ошибка индекса не откатывает запись в PG (её чинит reindex)."""
        try:
            vec = (await self.embedder.embed([self._text(row["key"], row["value"])]))[0]
            await self.qdrant.upsert(
                self.collection,
                points=[
                    qm.PointStruct(
                        id=point_id(f"{row['memory_id']}|{row['version']}"),
                        vector=vec,
                        payload={
                            "memory_id": str(row["memory_id"]),
                            "version": row["version"],
                            "owner_user_id": row["owner_user_id"],
                            "namespace": row["namespace"],
                            "key": row["key"],
                        },
                    )
                ],
                wait=True,
            )
            return None
        except Exception as e:  # noqa: BLE001
            return f"index_failed: {type(e).__name__}"

    async def _drop_old_points(self, memory_id, keep_version: int | None):
        """Удаляет из индекса версии факта, кроме указанной."""
        flt = [
            qm.FieldCondition(
                key="memory_id", match=qm.MatchValue(value=str(memory_id))
            )
        ]
        must_not = (
            [qm.FieldCondition(key="version", match=qm.MatchValue(value=keep_version))]
            if keep_version
            else []
        )
        try:
            await self.qdrant.delete(
                self.collection,
                points_selector=qm.FilterSelector(
                    filter=qm.Filter(must=flt, must_not=must_not)
                ),
                wait=True,
            )
            return None
        except Exception as e:  # noqa: BLE001
            return f"index_delete_failed: {type(e).__name__}"

    async def remember(
        self, ns: str, user_id: str, tenant_id: str, key: str, value: str
    ) -> dict:
        """Сохраняет новый факт (или пересоздаёт удалённый с новой версией)."""
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "select * from memories where namespace=$1 and owner_user_id=$2 and key=$3 "
                "for update",
                ns,
                user_id,
                key,
            )
            if row is not None and not row["deleted"]:
                raise MemoryError_("memory_key_exists_use_update", 409)
            # создаём новый факт или возвращаем удалённый с новой версией
            if row is None:
                row = await c.fetchrow(
                    "insert into memories (memory_id,namespace,owner_user_id,tenant_id,key,value,version) "
                    "values ($1,$2,$3,$4,$5,$6,1) returning *",
                    uuid.uuid4(),
                    ns,
                    user_id,
                    tenant_id,
                    key,
                    value,
                )
                op = "create"
            else:
                row = await c.fetchrow(
                    "update memories set value=$2, version=version+1, deleted=false, "
                    "updated_at=now() where memory_id=$1 returning *",
                    row["memory_id"],
                    value,
                )
                op = "recreate"
            # фиксируем операцию в журнале событий памяти
            await c.execute(
                "insert into memory_events (memory_id,version,op,value) values ($1,$2,$3,$4)",
                row["memory_id"],
                row["version"],
                op,
                value,
            )
        warn = await self._index(row)
        return self._view(row) | ({"index_warning": warn} if warn else {})

    async def update(self, ns: str, user_id: str, key: str, value: str) -> dict:
        """Меняет значение факта, version+1."""
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "update memories set value=$4, version=version+1, updated_at=now() "
                "where namespace=$1 and owner_user_id=$2 and key=$3 and not deleted returning *",
                ns,
                user_id,
                key,
                value,
            )
            if row is None:
                raise MemoryError_("memory_not_found", 404)
            await c.execute(
                "insert into memory_events (memory_id,version,op,value) values ($1,$2,'update',$3)",
                row["memory_id"],
                row["version"],
                value,
            )
        warn = await self._index(row) or await self._drop_old_points(
            row["memory_id"], row["version"]
        )
        return self._view(row) | ({"index_warning": warn} if warn else {})

    async def delete(
        self, ns: str, user_id: str, key: str, skip_index: bool = False
    ) -> dict:
        """Помечает факт удалённым, version+1, убирает точки из индекса."""
        async with self.pool.acquire() as c, c.transaction():
            row = await c.fetchrow(
                "update memories set deleted=true, version=version+1, updated_at=now() "
                "where namespace=$1 and owner_user_id=$2 and key=$3 and not deleted returning *",
                ns,
                user_id,
                key,
            )
            if row is None:
                raise MemoryError_("memory_not_found", 404)
            await c.execute(
                "insert into memory_events (memory_id,version,op) values ($1,$2,'delete')",
                row["memory_id"],
                row["version"],
            )
        # skip_index=True — управляемый сбой stale_vector_memory: индекс «не успел» удалить точку.
        warn = (
            "skipped_by_fault:stale_vector_memory"
            if skip_index
            else await self._drop_old_points(row["memory_id"], None)
        )
        return self._view(row) | ({"index_warning": warn} if warn else {})

    async def list(self, ns: str, user_id: str) -> list[dict]:
        """Действующие факты пользователя."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select * from memories where namespace=$1 and owner_user_id=$2 and not deleted "
                "order by key",
                ns,
                user_id,
            )
        return [self._view(r) for r in rows]

    async def retrieve(
        self, ns: str, user_id: str, query: str, top_k: int, min_score: float
    ) -> tuple[list[dict], dict]:
        """Поиск по смыслу с проверкой актуальности по PostgreSQL."""
        t0 = time.perf_counter()
        trace: dict = {
            "top_k": top_k,
            "min_score": min_score,
            "filter": {"owner_user_id": user_id, "namespace": ns},
        }
        # ищем кандидатов в Qdrant, при сбое берём последние факты из PostgreSQL
        try:
            vec = (await self.embedder.embed([query]))[0]
            res = await self.qdrant.query_points(
                self.collection,
                query=vec,
                limit=top_k * 2,
                with_payload=True,
                query_filter=qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="owner_user_id", match=qm.MatchValue(value=user_id)
                        ),
                        qm.FieldCondition(
                            key="namespace", match=qm.MatchValue(value=ns)
                        ),
                    ]
                ),
            )
            cands = [
                (p.payload["memory_id"], p.payload["version"], float(p.score))
                for p in res.points
            ]
            trace["source"] = "vector"
        except Exception as e:  # noqa: BLE001 — индекс недоступен: деградируем на источник истины
            trace["source"] = f"fallback_postgres_recent ({type(e).__name__})"
            async with self.pool.acquire() as c:
                rows = await c.fetch(
                    "select memory_id, version from memories where namespace=$1 and "
                    "owner_user_id=$2 and not deleted order by updated_at desc limit $3",
                    ns,
                    user_id,
                    top_k,
                )
            cands = [(str(r["memory_id"]), r["version"], None) for r in rows]
        # загружаем актуальные записи кандидатов из PostgreSQL
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select * from memories where memory_id = any($1::uuid[])",
                [uuid.UUID(m) for m, _, _ in cands],
            )
        truth = {str(r["memory_id"]): r for r in rows}
        # отбрасываем удалённые, заменённые, чужие и слабые по сходству кандидаты
        accepted, rejected = [], []
        for mid, ver, score in cands:
            r = truth.get(mid)
            if (
                r is None
                or r["deleted"]
                or r["version"] != ver
                or r["owner_user_id"] != user_id
            ):
                rejected.append(
                    {
                        "memory_id": mid,
                        "index_version": ver,
                        "reason": "deleted"
                        if r is not None and r["deleted"]
                        else "superseded"
                        if r is not None and r["version"] != ver
                        else "not_owner_or_missing",
                    }
                )
                continue
            if score is not None and score < min_score:
                rejected.append(
                    {"memory_id": mid, "reason": f"below_min_score:{score:.3f}"}
                )
                continue
            accepted.append(self._view(r) | {"score": score})
        # оставляем top_k и записываем решения в трассу
        accepted = accepted[:top_k]
        trace.update(
            {
                "candidates": [
                    {"memory_id": m, "version": v, "score": s} for m, v, s in cands
                ],
                "accepted": [
                    {
                        "memory_id": a["memory_id"],
                        "version": a["version"],
                        "score": a["score"],
                    }
                    for a in accepted
                ],
                "rejected_stale": rejected,
                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        )
        return accepted, trace

    async def reindex(self) -> dict:
        """Восстановление индекса из PG: только неудалённые факты, только их текущая версия."""
        if await self.qdrant.collection_exists(self.collection):
            await self.qdrant.delete_collection(self.collection)
        await self.ensure_collection()
        async with self.pool.acquire() as c:
            rows = await c.fetch("select * from memories where not deleted")
        for r in rows:
            await self._index(r)
        return {"reindexed_memories": len(rows)}

    @staticmethod
    def _view(r) -> dict:
        """Запись памяти для API."""
        return {
            "memory_id": str(r["memory_id"]),
            "key": r["key"],
            "value": r["value"],
            "version": r["version"],
            "deleted": r["deleted"],
            "owner_user_id": r["owner_user_id"],
            "updated_at": r["updated_at"].isoformat(),
        }
