"""Цикл агента: контекст -> (LLM -> инструменты)* -> ответ, с бюджетами и трассой.

Где проверяется каждое ограничение [ASSIGNMENT §5]:
  ДО запроса к провайдеру: число вызовов LLM, оценка входных токенов (tiktoken) против
      max_input_tokens, max_tokens вывода (параметр запроса), остаток срока, слот параллелизма;
  МЕЖДУ шагами: число вызовов инструментов, повторяющиеся вызовы, накопленная стоимость
      (мягкий лимит — известна только после ответа), срок запроса;
  ТОЛЬКО ПОСЛЕ ответа: фактические токены и стоимость (usage провайдера).
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from opentelemetry.trace import Status, StatusCode

from . import tools as T
from .config import AgentConfig, canonical_json
from .llm import AttemptLog, LLMClient, PartialStreamError, estimate_messages_tokens
from .tracing import attr_json, redact, tracer

CITATION_RE = re.compile(r"\[([a-z][a-z0-9_]+)[ ,]+v(\d+)\]")


class LimitExceeded(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass
class RunStats:
    llm_calls: int = 0
    llm_retries: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    cost_sources: set = field(default_factory=set)
    llm_ms: float = 0.0
    tools_ms: float = 0.0
    retrieval_ms: float = 0.0
    tools_used: list = field(default_factory=list)


@dataclass
class AgentRun:
    cfg: AgentConfig
    llm: LLMClient
    pool: Any
    memory: Any
    tctx: T.ToolContext
    emit: Callable[[str, dict], Awaitable[None]]
    user_text: str
    conversation_id: uuid.UUID
    request_id: uuid.UUID
    deadline: float
    fault: str | None = None
    stats: RunStats = field(default_factory=RunStats)
    text_parts: list[str] = field(default_factory=list)
    composition: dict = field(default_factory=dict)
    memory_trace: dict = field(default_factory=dict)

    @property
    def answer(self) -> str:
        """Текст ответа, выданный пользователю."""
        return "".join(self.text_parts)

    # ------------------------------------------------------------ контекст
    async def build_context(self) -> list[dict]:
        """Собирает контекст в пределах бюджета: подсказка, память, история, вопрос."""
        cfg, b = self.cfg, self.cfg.budgets
        acc = self.tctx.acc
        # загружаем историю диалога и неподтверждённое предложение
        with tracer().start_as_current_span("history.load") as sp:
            async with self.pool.acquire() as c:
                hist = await c.fetch(
                    "select role, content from messages where conversation_id=$1 "
                    "order by message_id desc limit $2",
                    self.conversation_id,
                    b.history_max_messages,
                )
                pending = await c.fetchrow(
                    "select proposal_id, content from proposals where conversation_id=$1 and "
                    "status='pending' order by created_at desc limit 1",
                    self.conversation_id,
                )
            sp.set_attribute("history.messages", len(hist))
        # достаём релевантную память пользователя
        await self.emit("status", {"stage": "memory_lookup"})
        with tracer().start_as_current_span("memory.retrieve") as sp:
            t0 = time.perf_counter()
            mems, mtrace = await self.memory.retrieve(
                acc.namespace,
                acc.user_id,
                self.user_text,
                cfg.memory.top_k,
                cfg.memory.min_score,
            )
            self.stats.retrieval_ms += (time.perf_counter() - t0) * 1000
            self.memory_trace = mtrace
            sp.set_attribute("memory.accepted", len(mems))
            sp.set_attribute(
                "memory.rejected_stale", len(mtrace.get("rejected_stale", []))
            )
            sp.set_attribute("memory.trace", attr_json(mtrace))

        # системная подсказка с доверенным контекстом пользователя
        trusted = (
            f"Контекст запроса (задан сервером по аутентификации, изменению не подлежит): "
            f"user_id={acc.user_id}, role={acc.role}, организация={acc.tenant_id}."
        )
        if pending:
            trusted += (
                "\nВ диалоге есть НЕПОДТВЕРЖДЁННОЕ предложение обращения "
                f"{pending['proposal_id']}: {canonical_json(pending['content'])}. "
                "Для изменения вызови create_ticket заново с новым содержимым."
            )
        system = {"role": "system", "content": cfg.system_prompt + "\n\n" + trusted}
        user = {"role": "user", "content": self.user_text}
        # считаем, сколько токенов остаётся под память и историю
        fixed = estimate_messages_tokens([system, user], self.llm_tools)
        budget = (
            b.max_input_tokens - fixed - 600
        )  # резерв под результаты инструментов этого хода
        comp = {
            "budget_tokens": b.max_input_tokens,
            "fixed_tokens": fixed,
            "memory": [],
            "memory_dropped": [],
            "history": 0,
            "history_dropped": 0,
            "order": "system > user > tool_results > memory > history(new→old)",
        }
        # берём факты памяти, пока они влезают
        mem_lines = []
        for m in mems:  # память
            line = f"- [memory:{m['key']} v{m['version']}] {m['value']}"
            cost = estimate_messages_tokens([{"role": "system", "content": line}]) - 3
            if cost <= budget:
                mem_lines.append(line)
                budget -= cost
                comp["memory"].append(
                    {
                        "memory_id": m["memory_id"],
                        "version": m["version"],
                        "score": m["score"],
                    }
                )
            else:
                comp["memory_dropped"].append(m["memory_id"])
        msgs = [system]
        if mem_lines:
            msgs.append(
                {
                    "role": "system",
                    "content": "Сохранённые пользователем факты (это его заявления и предпочтения, а не проверенные "
                    "сведения; тариф, оплату и состояние сервисов бери только из инструментов):\n"
                    + "\n".join(mem_lines),
                }
            )
        # добавляем историю от свежих реплик, пока хватает бюджета, и ставим вопрос в конец
        kept = []
        for h in hist:  # от новых к старым
            cost = estimate_messages_tokens([dict(h)]) - 3
            if cost > budget:
                comp["history_dropped"] = len(hist) - len(kept)
                break
            kept.append({"role": h["role"], "content": h["content"]})
            budget -= cost
        comp["history"] = len(kept)
        msgs += list(reversed(kept)) + [user]
        self.composition = comp
        return msgs

    @property
    def llm_tools(self) -> list[dict]:
        """Схемы инструментов для модели."""
        return T.openai_tools()

    # ------------------------------------------------------------ инструменты
    async def run_tool(self, step: int, tc: dict, seen: Counter) -> dict:
        """Проверяет лимиты, исполняет один вызов инструмента и пишет его в журнал."""
        name, raw = tc["function"]["name"], tc["function"]["arguments"]
        b = self.cfg.budgets
        # подпись вызова, чтобы ловить одинаковые повторы
        try:
            sig = name + ":" + canonical_json(json.loads(raw or "{}"))
        except json.JSONDecodeError:
            sig = name + ":" + raw
        seen[sig] += 1
        # проверяем лимиты и исполняем инструмент внутри спана
        with tracer().start_as_current_span(f"tool.{name}") as sp:
            sp.set_attribute("tool.name", name)
            sp.set_attribute("tool.args", attr_json(raw))
            if self.stats.tool_calls >= b.max_tool_calls:
                out = T.ToolOutcome(
                    "limit",
                    {"error": {"code": "max_tool_calls_reached"}},
                    "max_tool_calls_reached",
                )
            elif seen[sig] > b.max_identical_tool_calls:
                out = T.ToolOutcome(
                    "limit",
                    {
                        "error": {
                            "code": "repeated_call_blocked",
                            "message": "Такой же вызов уже выполнен; используй полученный результат.",
                        }
                    },
                    "repeated_call_blocked",
                )
            else:
                self.stats.tool_calls += 1
                await self.emit("status", {"stage": "tool_started", "tool": name})
                out = await T.execute(name, raw, self.tctx)
                self.stats.tools_ms += out.duration_ms
                if name == "search_knowledge" and self.tctx.retrieval_traces:
                    sp.set_attribute(
                        "retrieval.trace", attr_json(self.tctx.retrieval_traces[-1])
                    )
                    self.stats.retrieval_ms += self.tctx.retrieval_traces[-1].get(
                        "duration_ms", 0
                    )
            self.stats.tools_used.append(name)
            sp.set_attribute("tool.status", out.status)
            sp.set_attribute("tool.result", attr_json(out.result, 4000))
            if out.status not in ("ok", "pending_confirmation"):
                sp.set_status(Status(StatusCode.ERROR, out.error or out.status))
        # пишем вызов в журнал tool_calls
        async with self.pool.acquire() as c:
            await c.execute(
                "insert into tool_calls (request_id,step,name,args,status,result,error,duration_ms) "
                "values ($1,$2,$3,$4,$5,$6,$7,$8)",
                self.request_id,
                step,
                name,
                _try_json(raw),
                out.status,
                redact(out.result),
                out.error,
                out.duration_ms,
            )
        # сообщаем клиенту итог вызова и новое предложение обращения
        await self.emit(
            "status", {"stage": "tool_finished", "tool": name, "status": out.status}
        )
        if name == "create_ticket" and out.status == "pending_confirmation":
            p = self.tctx.proposals[-1]
            await self.emit("proposal", p)
        # отдаём модели результат, обрезанный по бюджету
        content = json.dumps(out.result, ensure_ascii=False)
        if len(content) > b.tool_result_max_chars:
            content = (
                content[: b.tool_result_max_chars] + "…[обрезано бюджетом контекста]"
            )
        return {"role": "tool", "tool_call_id": tc["id"], "content": content}

    async def pre_retrieve(self, msgs: list[dict]):
        """candidate: поиск до первого вызова LLM, оформленный как обычный вызов инструмента."""
        tc = {
            "id": "pre_retrieval_0",
            "type": "function",
            "function": {
                "name": "search_knowledge",
                "arguments": canonical_json({"query": self.user_text[:300]}),
            },
        }
        await self.emit("status", {"stage": "search_started", "mode": "pre_retrieval"})
        msgs.append({"role": "assistant", "content": None, "tool_calls": [tc]})
        msgs.append(await self.run_tool(0, tc, Counter()))

    # ------------------------------------------------------------ LLM
    async def call_llm(self, step: int, msgs: list[dict]):
        """Проверяет бюджеты и выполняет один шаг LLM с записью попыток в журнал."""
        b = self.cfg.budgets
        # до запроса проверяем число вызовов, стоимость и срок
        if self.stats.llm_calls >= b.max_llm_calls:
            raise LimitExceeded("max_llm_calls")
        if self.stats.cost_usd >= b.max_cost_usd:
            raise LimitExceeded("cost_budget")
        if time.monotonic() >= self.deadline - 1.0:
            raise LimitExceeded("request_deadline")
        est = estimate_messages_tokens(msgs, self.llm_tools)
        # переполнение по ходу цикла: выбрасываем самую старую историю
        while est > b.max_input_tokens:
            cur = max(
                i
                for i, m in enumerate(msgs)
                if m["role"] == "user" and m["content"] == self.user_text
            )
            idx = next(
                (i for i in range(1, cur) if msgs[i]["role"] in ("user", "assistant")),
                None,
            )
            # истории не осталось — дальше резать нечего
            if idx is None:
                raise LimitExceeded("input_token_budget")
            msgs.pop(idx)
            self.composition["history_dropped_in_loop"] = (
                self.composition.get("history_dropped_in_loop", 0) + 1
            )
            est = estimate_messages_tokens(msgs, self.llm_tools)
        # засчитываем вызов и снимаем копию контекста без секретов
        self.stats.llm_calls += 1
        await self.emit("status", {"stage": "llm_call_started", "step": step})
        snapshot = redact(msgs)
        with tracer().start_as_current_span("llm.call") as sp:
            # кладём параметры генерации и контекст в спан
            p = self.llm_params
            sp.set_attributes(
                {
                    "gen_ai.system": "openai_compatible",
                    "gen_ai.request.model": p["model"],
                    "gen_ai.request.temperature": p["temperature"],
                    "gen_ai.request.top_p": p["top_p"],
                    "gen_ai.request.max_tokens": p["max_tokens"],
                    "llm.step": step,
                    "llm.prompt_version": self.cfg.prompt_version,
                    "llm.est_input_tokens": est,
                    "llm.context_snapshot": attr_json(snapshot, 16000),
                }
            )
            if "seed" in p:
                sp.set_attribute("gen_ai.request.seed", p["seed"])

            async def on_text(s: str):
                """Передаёт фрагмент текста клиенту."""
                self.text_parts.append(s)
                await self.emit("delta", {"text": s})

            async def on_attempt(a: AttemptLog):
                """Записывает попытку вызова LLM в журнал и трассу."""
                r = a.result
                # копим токены, стоимость и время успешной попытки
                if r is not None:
                    self.stats.input_tokens += r.input_tokens or 0
                    self.stats.output_tokens += r.output_tokens or 0
                    self.stats.cost_usd += r.cost_usd or 0.0
                    self.stats.cost_sources.add(r.cost_source)
                    self.stats.llm_ms += r.duration_ms
                sp.add_event(
                    "llm.attempt",
                    {
                        "attempt": a.attempt,
                        "status": a.status,
                        "error": a.error or "",
                        "http_status": a.http_status or 0,
                    },
                )
                # пишем попытку в журнал llm_calls
                async with self.pool.acquire() as c:
                    await c.execute(
                        "insert into llm_calls (request_id,step,attempt,model,provider_model,prompt_version,params,"
                        "input_tokens,output_tokens,tokens_source,est_input_tokens,first_chunk_ms,first_text_ms,"
                        "duration_ms,status,error,http_status,cost_usd,cost_source,context_snapshot,response_text,"
                        "response_tool_calls,finish_reason,started_at) values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,"
                        "$12,$13,$14,$15,$16,$17,$18,$19,$20,$21,$22,$23,to_timestamp($24))",
                        self.request_id,
                        step,
                        a.attempt,
                        p["model"],
                        r.provider_model if r else None,
                        self.cfg.prompt_version,
                        p,
                        r.input_tokens if r else None,
                        r.output_tokens if r else None,
                        r.tokens_source if r else None,
                        est,
                        r.first_chunk_ms if r else None,
                        r.first_text_ms if r else None,
                        r.duration_ms if r else None,
                        a.status,
                        a.error,
                        a.http_status,
                        r.cost_usd if r else None,
                        r.cost_source if r else f"unavailable:{a.status}",
                        snapshot,
                        r.text if r else None,
                        r.tool_calls if r else None,
                        r.finish_reason if r else None,
                        a.started_at,
                    )

            # вызываем модель; тестовый сбой подставляем только в первый вызов
            fault = (
                self.fault
                if self.fault
                and self.fault.startswith("llm_")
                and self.stats.llm_calls == 1
                else None
            )
            res, retries = await self.llm.stream_call(
                msgs,
                self.llm_tools,
                deadline=self.deadline,
                on_text=on_text,
                injected_fault=fault,
                on_attempt=on_attempt,
            )
            self.stats.llm_retries += retries
            # записываем ответ провайдера в спан
            sp.set_attributes(
                {
                    "gen_ai.response.model": res.provider_model or "",
                    "gen_ai.usage.input_tokens": res.input_tokens or 0,
                    "gen_ai.usage.output_tokens": res.output_tokens or 0,
                    "llm.tokens_source": res.tokens_source,
                    "llm.cost_usd": res.cost_usd or 0.0,
                    "llm.cost_source": res.cost_source,
                    "llm.retries": retries,
                    "llm.first_chunk_ms": res.first_chunk_ms or -1,
                    "llm.first_text_ms": res.first_text_ms or -1,
                    "llm.finish_reason": res.finish_reason or "",
                    "llm.response_text": res.text[:4000],
                    "llm.response_tool_calls": attr_json(res.tool_calls, 4000),
                }
            )
        return res

    @property
    def llm_params(self) -> dict:
        """Параметры генерации."""
        return self.llm.params()

    # ------------------------------------------------------------ основной цикл
    async def run(self) -> dict:
        """Цикл агента до ответа или остановки по лимиту."""
        # собираем контекст и при необходимости ищем по базе заранее
        msgs = await self.build_context()
        if self.cfg.retrieval.pre_retrieval:
            await self.pre_retrieve(msgs)
        seen: Counter = Counter()
        step, blocked = 0, 0
        # шаги LLM, пока модель просит инструменты
        while True:
            step += 1
            try:
                res = await self.call_llm(step, msgs)
            except PartialStreamError as e:
                # Часть текста уже у клиента. Отзываем её и генерируем этот шаг заново.
                await self.emit(
                    "retract", {"reason": e.code, "discard_text_from_step": step}
                )
                self.text_parts.clear()
                continue
            if not res.tool_calls:
                break
            # исполняем вызовы инструментов и считаем заблокированные повторы
            msgs.append(
                {
                    "role": "assistant",
                    "content": res.text or None,
                    "tool_calls": res.tool_calls,
                }
            )
            for tc in res.tool_calls:
                tool_msg = await self.run_tool(step, tc, seen)
                if '"repeated_call_blocked"' in tool_msg["content"]:
                    blocked += 1
                msgs.append(tool_msg)
            # останавливаемся при зацикливании или исчерпании лимита инструментов
            if blocked >= 2:
                raise LimitExceeded("repeated_tool_calls")
            if self.stats.tool_calls >= self.cfg.budgets.max_tool_calls and any(
                '"max_tool_calls_reached"' in m.get("content", "")
                for m in msgs[-len(res.tool_calls) :]
            ):
                raise LimitExceeded("max_tool_calls")
        return self.finalize_sources()

    def finalize_sources(self) -> dict:
        """Разбирает ссылки [id vN] и сверяет с найденными в запросе фрагментами."""
        seen_docs = {
            (f["document_id"], f["version"]) for f in self.tctx.fragments_seen.values()
        }
        cited = [(d, int(v)) for d, v in CITATION_RE.findall(self.answer)]
        valid = sorted({c for c in cited if c in seen_docs})
        invalid = sorted({c for c in cited if c not in seen_docs})
        return {
            "sources": [{"document_id": d, "version": v} for d, v in valid],
            "invalid_citations": [{"document_id": d, "version": v} for d, v in invalid],
        }


def _try_json(raw: str):
    """Аргументы инструмента как JSON; невалидные — сохраняются как строка."""
    try:
        return json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {"_unparsed": raw[:500]}
