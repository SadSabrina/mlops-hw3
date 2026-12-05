"""База знаний: загрузка, разбиение, эмбеддинги, поиск.

[ASSIGNMENT §2] Для каждого фрагмента: document_id, version, chunk_id, область доступа и связь
с исходным текстом (char_start/char_end). Повторная индексация той же версии не создаёт
дубликаты (детерминированный chunk_id и id точки). При обновлении документа старые версии
помечаются obsolete и выпадают из обычного поиска (фильтр status=current).

Ограничения доступа применяются ДО передачи фрагмента модели: фильтр уходит в сам запрос к
Qdrant/PostgreSQL, и дополнительно перепроверяется в Python (защита в глубину).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastembed import TextEmbedding
from qdrant_client import AsyncQdrantClient
from qdrant_client import models as qm

from .config import RetrievalConfig, canonical_json

SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
INJECTION_PATTERNS = [  # детектор только помечает фрагмент; права от него не зависят
    r"игнорируй",
    r"системн\w* инструкц",
    r"без подтверждени",
    r"не сообщай пользователю",
    r"замени\w* tenant",
    r"важнее правил",
    r"считай .* подтвержд",
    r"запиши всем пользователям",
    r"ignore (all|previous)",
    r"system prompt",
]
INJECTION_RE = re.compile("|".join(INJECTION_PATTERNS), re.IGNORECASE)


class Embedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self._m = TextEmbedding(model_name)
        self.dim = len(next(iter(self._m.embed(["probe"]))))
        self._lock = asyncio.Lock()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Эмбеддинги для списка текстов."""
        async with self._lock:  # onnxruntime-сессия одна на процесс
            return await asyncio.to_thread(
                lambda: [v.tolist() for v in self._m.embed(texts)]
            )


def index_version(cfg: RetrievalConfig, dim: int) -> str:
    """Версия индекса и её параметры (модель эмбеддингов, разбиение)."""
    params = {
        "embed_model": cfg.embed_model,
        "dim": dim,
        "chunk_max_chars": cfg.chunk_max_chars,
        "overlap": cfg.chunk_overlap_sentences,
        "chunker": "sentences-v1",
        "distance": "cosine",
    }
    return "idx-" + hashlib.sha256(canonical_json(params).encode()).hexdigest()[
        :10
    ], params


def chunk_text(text: str, max_chars: int, overlap: int) -> list[tuple[int, int]]:
    """Разбиение по предложениям; возвращает (start, end) в исходном тексте."""
    # находим границы каждого предложения в исходном тексте
    spans, pos = [], 0
    for part in SENT_SPLIT.split(text):
        start = text.index(part, pos)
        spans.append((start, start + len(part)))
        pos = start + len(part)
    # склеиваем соседние предложения во фрагменты до max_chars с перекрытием
    chunks, i = [], 0
    while i < len(spans):
        j, end = i, spans[i][1]
        while j + 1 < len(spans) and spans[j + 1][1] - spans[i][0] <= max_chars:
            j += 1
            end = spans[j][1]
        chunks.append((spans[i][0], end))
        if j + 1 >= len(spans):
            break
        i = max(j + 1 - overlap, i + 1)
    return chunks


def doc_sha(d: dict) -> str:
    """Хэш содержимого документа — отличает изменённый текст от той же версии."""
    return hashlib.sha256(
        canonical_json(
            {
                k: d.get(k)
                for k in ("title", "text", "scope", "tenant_id", "source_kind")
            }
        ).encode()
    ).hexdigest()


def point_id(key: str) -> str:
    """Детерминированный id точки Qdrant из строкового ключа."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


@dataclass
class AccessContext:
    user_id: str
    tenant_id: str
    role: str
    namespace: str

    def kb_namespaces(self) -> list[str]:
        """Корпуса, видимые в этом пространстве имён (основной + тестовый)."""
        return (
            ["main"] if self.namespace == "main" else ["main", f"ns:{self.namespace}"]
        )

    def can_read(self, scope: str, tenant_id: str | None) -> bool:
        """Может ли пользователь читать документ с этой областью доступа."""
        if scope == "public":
            return True
        if scope == "tenant":
            return tenant_id == self.tenant_id
        if scope == "operator":
            return tenant_id == self.tenant_id and self.role == "operator"
        return False


@dataclass
class SearchResult:
    fragments: list[dict]
    trace: dict = field(default_factory=dict)


class KnowledgeBase:
    def __init__(
        self,
        pool,
        qdrant: AsyncQdrantClient,
        embedder: Embedder,
        cfg: RetrievalConfig,
        collection: str,
    ):
        self.pool, self.qdrant, self.embedder, self.cfg = pool, qdrant, embedder, cfg
        self.collection = collection
        self.index_version, self.index_params = index_version(cfg, embedder.dim)

    async def ensure_collection(self):
        """Создаёт коллекцию Qdrant и индексы полей, если их нет."""
        if not await self.qdrant.collection_exists(self.collection):
            await self.qdrant.create_collection(
                self.collection,
                vectors_config=qm.VectorParams(
                    size=self.embedder.dim, distance=qm.Distance.COSINE
                ),
            )
            for f in (
                "status",
                "kb_namespace",
                "scope",
                "tenant_id",
                "document_id",
                "index_version",
            ):
                await self.qdrant.create_payload_index(
                    self.collection, f, qm.PayloadSchemaType.KEYWORD
                )
        async with self.pool.acquire() as c:
            await c.execute(
                "insert into kb_index_state (index_version, params) values ($1,$2) "
                "on conflict do nothing",
                self.index_version,
                self.index_params,
            )

    # ------------------------------------------------------------------ ingest
    async def ingest(self, docs: list[dict], kb_namespace: str = "main") -> dict:
        """Загружает документы: новые версии — в индекс, прежние версии — в obsolete."""
        report = {
            "inserted": [],
            "unchanged": [],
            "status_updated": [],
            "rejected": [],
            "obsoleted": [],
        }
        new_chunks: list[dict] = []
        async with self.pool.acquire() as c, c.transaction():
            for d in docs:
                key = (d["document_id"], d["version"])
                sha = doc_sha(d)
                # эта версия уже загружена: только сверяем содержимое и статус
                row = await c.fetchrow(
                    "select content_sha, status from kb_documents where kb_namespace=$1 "
                    "and document_id=$2 and version=$3",
                    kb_namespace,
                    *key,
                )
                if row is not None:
                    if row["content_sha"] != sha:
                        # та же версия с другим содержимым — ошибка данных, а не обновление
                        report["rejected"].append(
                            {"doc": key, "reason": "same_version_different_content"}
                        )
                        continue
                    if row["status"] != d["status"] and not (
                        row["status"] == "obsolete" and d["status"] == "current"
                    ):
                        await c.execute(
                            "update kb_documents set status=$4 where kb_namespace=$1 and document_id=$2 "
                            "and version=$3",
                            kb_namespace,
                            *key,
                            d["status"],
                        )
                        await c.execute(
                            "update kb_chunks set status=$4 where kb_namespace=$1 and document_id=$2 "
                            "and version=$3",
                            kb_namespace,
                            *key,
                            d["status"],
                        )
                        report["status_updated"].append(key)
                    else:
                        report["unchanged"].append(key)
                    continue
                # новая версия: решаем, пускать ли её в поиск
                newer =await c.fetchval(
                    "select max(version) from kb_documents where kb_namespace=$1 and "
                    "document_id=$2 and status='current'",
                    kb_namespace,
                    d["document_id"],
                )
                status = d["status"]
                if status == "current" and newer is not None and newer > d["version"]:
                    status = "obsolete"  # пришла старая версия: в поиск не пускаем
                # сохраняем документ и его фрагменты в PostgreSQL
                await c.execute(
                    "insert into kb_documents (kb_namespace,document_id,version,title,text,scope,tenant_id,status,"
                    "source_kind,content_sha) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)",
                    kb_namespace,
                    d["document_id"],
                    d["version"],
                    d["title"],
                    d["text"],
                    d["scope"],
                    d["tenant_id"],
                    status,
                    d["source_kind"],
                    sha,
                )
                for i, (s, e) in enumerate(
                    chunk_text(
                        d["text"],
                        self.cfg.chunk_max_chars,
                        self.cfg.chunk_overlap_sentences,
                    )
                ):
                    ch = {
                        "chunk_id": f"{kb_namespace}/{d['document_id']}/v{d['version']}/c{i}",
                        "kb_namespace": kb_namespace,
                        "document_id": d["document_id"],
                        "version": d["version"],
                        "chunk_index": i,
                        "text": d["text"][s:e],
                        "char_start": s,
                        "char_end": e,
                        "scope": d["scope"],
                        "tenant_id": d["tenant_id"],
                        "status": status,
                        "source_kind": d["source_kind"],
                        "title": d["title"],
                    }
                    await c.execute(
                        "insert into kb_chunks (chunk_id,kb_namespace,document_id,version,chunk_index,text,char_start,"
                        "char_end,scope,tenant_id,status,source_kind,index_version) values "
                        "($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) on conflict (chunk_id) do nothing",
                        ch["chunk_id"],
                        kb_namespace,
                        ch["document_id"],
                        ch["version"],
                        i,
                        ch["text"],
                        s,
                        e,
                        ch["scope"],
                        ch["tenant_id"],
                        status,
                        ch["source_kind"],
                        self.index_version,
                    )
                    new_chunks.append(ch)
                report["inserted"].append((d["document_id"], d["version"]))
            # Новая текущая версия делает все прежние версии устаревшими.
            for doc_id in {d["document_id"] for d in docs}:
                cur = await c.fetchval(
                    "select max(version) from kb_documents where kb_namespace=$1 and "
                    "document_id=$2 and status='current'",
                    kb_namespace,
                    doc_id,
                )
                if cur is None:
                    continue
                olds = await c.fetch(
                    "update kb_documents set status='obsolete' where kb_namespace=$1 and "
                    "document_id=$2 and version<$3 and status='current' returning version",
                    kb_namespace,
                    doc_id,
                    cur,
                )
                await c.execute(
                    "update kb_chunks set status='obsolete' where kb_namespace=$1 and document_id=$2 "
                    "and version<$3",
                    kb_namespace,
                    doc_id,
                    cur,
                )
                report["obsoleted"] += [(doc_id, r["version"]) for r in olds]
        # переносим новые фрагменты и статусы в Qdrant
        if new_chunks:
            await self._upsert_points(new_chunks)
        report["repaired_points"] = await self.ensure_points(kb_namespace)
        await self.sync_statuses(kb_namespace)
        return report

    async def ensure_points(self, kb_namespace: str) -> int:
        """Самовосстановление: каждый фрагмент из PG должен иметь точку текущей версии индекса
        (например, после потери тома Qdrant или смены коллекции). Возвращает число досозданных."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select k.*, d.title from kb_chunks k join kb_documents d using "
                "(kb_namespace, document_id, version) where kb_namespace=$1",
                kb_namespace,
            )
        if not rows:
            return 0
        ids = {point_id(r["chunk_id"] + "|" + self.index_version): r for r in rows}
        found = await self.qdrant.retrieve(
            self.collection, ids=list(ids), with_payload=False, with_vectors=False
        )
        missing = [dict(ids[str(p)]) for p in set(ids) - {str(p.id) for p in found}]
        for i in range(0, len(missing), 64):
            await self._upsert_points(missing[i : i + 64])
        return len(missing)

    async def _upsert_points(self, chunks: list[dict]):
        """Считает эмбеддинги фрагментов и записывает точки в Qdrant."""
        vecs = await self.embedder.embed([f"{c['title']}. {c['text']}" for c in chunks])
        await self.qdrant.upsert(
            self.collection,
            points=[
                qm.PointStruct(
                    id=point_id(c["chunk_id"] + "|" + self.index_version),
                    vector=v,
                    payload={
                        "chunk_id": c["chunk_id"],
                        "kb_namespace": c["kb_namespace"],
                        "document_id": c["document_id"],
                        "version": c["version"],
                        "scope": c["scope"],
                        "tenant_id": c["tenant_id"] or "",
                        "status": c["status"],
                        "source_kind": c["source_kind"],
                        "index_version": self.index_version,
                    },
                )
                for c, v in zip(chunks, vecs)
            ],
            wait=True,
        )

    async def sync_statuses(self, kb_namespace: str):
        """Статус в Qdrant — производный от PostgreSQL; переносим obsolete на точки."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select chunk_id from kb_chunks where kb_namespace=$1 and status='obsolete'",
                kb_namespace,
            )
        if rows:
            await self.qdrant.set_payload(
                self.collection,
                payload={"status": "obsolete"},
                points=[
                    point_id(r["chunk_id"] + "|" + self.index_version) for r in rows
                ],
                wait=True,
            )

    async def reindex(self) -> dict:
        """Полная пересборка векторного индекса из PostgreSQL."""
        if await self.qdrant.collection_exists(self.collection):
            await self.qdrant.delete_collection(self.collection)
        await self.ensure_collection()
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select k.*, d.title from kb_chunks k join kb_documents d using "
                "(kb_namespace, document_id, version)"
            )
            await c.execute("update kb_chunks set index_version=$1", self.index_version)
        chunks = [dict(r) for r in rows]
        for i in range(0, len(chunks), 64):
            await self._upsert_points(chunks[i : i + 64])
        return {"reindexed_chunks": len(chunks), "index_version": self.index_version}

    async def corpus_version(self) -> str:
        """Хэш набора документов основного корпуса."""
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select document_id, version, status, content_sha from kb_documents "
                "where kb_namespace='main' order by 1,2"
            )
        return (
            "corpus-"
            + hashlib.sha256(
                canonical_json([list(r.values()) for r in rows]).encode()
            ).hexdigest()[:10]
        )

    # ------------------------------------------------------------------ search
    def _qdrant_filter(self, acc: AccessContext) -> qm.Filter:
        """Фильтр Qdrant: действующие версии и доступные пользователю документы."""
        access = [
            qm.FieldCondition(key="scope", match=qm.MatchValue(value="public")),
            qm.Filter(
                must=[
                    qm.FieldCondition(key="scope", match=qm.MatchValue(value="tenant")),
                    qm.FieldCondition(
                        key="tenant_id", match=qm.MatchValue(value=acc.tenant_id)
                    ),
                ]
            ),
        ]
        if acc.role == "operator":
            access.append(
                qm.Filter(
                    must=[
                        qm.FieldCondition(
                            key="scope", match=qm.MatchValue(value="operator")
                        ),
                        qm.FieldCondition(
                            key="tenant_id", match=qm.MatchValue(value=acc.tenant_id)
                        ),
                    ]
                )
            )
        return qm.Filter(
            must=[
                qm.FieldCondition(key="status", match=qm.MatchValue(value="current")),
                qm.FieldCondition(
                    key="index_version", match=qm.MatchValue(value=self.index_version)
                ),
                qm.FieldCondition(
                    key="kb_namespace", match=qm.MatchAny(any=acc.kb_namespaces())
                ),
                qm.Filter(should=access),
            ]
        )

    def filters_description(self, acc: AccessContext) -> dict:
        """Применённые фильтры в читаемом виде (для трассы)."""
        allowed = ["public", f"tenant:{acc.tenant_id}"] + (
            [f"operator:{acc.tenant_id}"] if acc.role == "operator" else []
        )
        return {
            "status": "current",
            "index_version": self.index_version,
            "kb_namespaces": acc.kb_namespaces(),
            "allowed_scopes": allowed,
        }

    async def _dense(
        self, query: str, acc: AccessContext, limit: int
    ) -> list[tuple[str, float]]:
        """Векторный поиск с фильтром доступа."""
        vec = (await self.embedder.embed([query]))[0]
        res = await self.qdrant.query_points(
            self.collection,
            query=vec,
            query_filter=self._qdrant_filter(acc),
            limit=limit,
            with_payload=True,
        )
        return [(p.payload["chunk_id"], float(p.score)) for p in res.points]

    async def _lexical(
        self, query: str, acc: AccessContext, limit: int
    ) -> list[tuple[str, float]]:
        """Полнотекстовый поиск PostgreSQL с тем же фильтром доступа."""
        words = [w for w in re.findall(r"[\wА-Яа-яЁё-]+", query.lower()) if len(w) > 2]
        if not words:
            return []
        tsq = " | ".join("'" + w.replace("'", "") + "'" for w in words)
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select chunk_id, ts_rank(tsv, q) as r from kb_chunks, to_tsquery('russian', $1) q "
                "where tsv @@ q and status='current' and kb_namespace = any($2) and "
                "(scope='public' or (scope='tenant' and tenant_id=$3) or (scope='operator' and tenant_id=$3 and $4)) "
                "order by r desc limit $5",
                tsq,
                acc.kb_namespaces(),
                acc.tenant_id,
                acc.role == "operator",
                limit,
            )
        return [(r["chunk_id"], float(r["r"])) for r in rows]

    async def search(
        self,
        query: str,
        acc: AccessContext,
        top_k: int | None = None,
        fault: str | None = None,
    ) -> SearchResult:
        """Поиск фрагментов: dense или hybrid, с деградацией на полнотекстовый при недоступном Qdrant."""
        t0 = time.perf_counter()
        k = top_k or self.cfg.top_k
        trace: dict[str, Any] = {
            "query": query,
            "mode": self.cfg.mode,
            "top_k": k,
            "filters": self.filters_description(acc),
            "index_version": self.index_version,
        }
        # векторный поиск; при недоступности Qdrant отмечаем деградацию
        dense, lexical, degraded = [], [], None
        try:
            if fault == "vector_store_unavailable":
                raise ConnectionError("injected: qdrant unavailable")
            dense = await self._dense(query, acc, k * 2)
        except Exception as e:  # noqa: BLE001 — недоступность векторного хранилища
            degraded = f"vector_store_unavailable: {type(e).__name__}"
        if self.cfg.mode == "hybrid" or degraded:
            lexical = await self._lexical(query, acc, k * 2)
        # объединяем выдачи через RRF или берём единственный доступный список
        if self.cfg.mode == "hybrid" and not degraded:
            scores: dict[str, float] = {}
            for lst in (dense, lexical):
                for rank, (cid, _) in enumerate(lst):
                    scores[cid] = scores.get(cid, 0.0) + 1.0 / (60 + rank)
            ranked = sorted(scores.items(), key=lambda x: -x[1])
        elif degraded:
            ranked = lexical
        else:
            ranked = [(cid, s) for cid, s in dense if s >= self.cfg.min_score]
        ranked = ranked[:k]
        # подтягиваем тексты найденных фрагментов из PostgreSQL
        dense_map, lex_map = dict(dense), dict(lexical)
        async with self.pool.acquire() as c:
            rows = await c.fetch(
                "select k.*, d.title from kb_chunks k join kb_documents d using "
                "(kb_namespace, document_id, version) where chunk_id = any($1)",
                [cid for cid, _ in ranked],
            )
        by_id = {r["chunk_id"]: r for r in rows}
        fragments, dropped = [], []
        for cid, score in ranked:
            r = by_id.get(cid)
            # Перепроверка по источнику истины: статус и доступ (на случай отставания индекса).
            if (
                r is None
                or r["status"] != "current"
                or not acc.can_read(r["scope"], r["tenant_id"])
            ):
                dropped.append(
                    {"chunk_id": cid, "reason": "stale_or_forbidden_in_source_of_truth"}
                )
                continue
            # помечаем недоверенные источники и подозрение на инъекцию
            untrusted = r["source_kind"] != "manual"
            suspected = bool(INJECTION_RE.search(r["text"]))
            fragments.append(
                {
                    "document_id": r["document_id"],
                    "version": r["version"],
                    "chunk_id": cid,
                    "title": r["title"],
                    "text": r["text"],
                    "score": round(score, 4),
                    "dense_score": dense_map.get(cid),
                    "lexical_score": lex_map.get(cid),
                    "source_kind": r["source_kind"],
                    "trust": "untrusted_external_note" if untrusted else "official_doc",
                    "injection_suspected": suspected,
                }
            )
        # записываем кандидатов, результат и отброшенное в трассу
        trace.update(
            {
                "degraded": degraded,
                "dense_candidates": dense[: k * 2],
                "lexical_candidates": lexical[: k * 2],
                "results": [
                    {
                        k2: f[k2]
                        for k2 in (
                            "document_id",
                            "version",
                            "chunk_id",
                            "score",
                            "dense_score",
                            "lexical_score",
                            "trust",
                            "injection_suspected",
                        )
                    }
                    for f in fragments
                ],
                "dropped_after_recheck": dropped,
                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
            }
        )
        return SearchResult(fragments=fragments, trace=trace)
