"""Управляемый имитатор OpenAI-совместимого провайдера (stream + tool calls).

Назначение [ASSIGNMENT §7, §8]: проверять контракты и сбои без платных вызовов.
Качество агента он НЕ подтверждает: «мозг» — простые правила по ключевым словам.

Сбои задаются маркером в последнем сообщении пользователя (видны в тестах, не нужен общий стейт):
  [[mock:429]] / [[mock:500]]     — первый вызов с этим текстом падает, следующий успешен
  [[mock:429x9]]                  — падает всегда (исчерпание повторов)
  [[mock:hang]]                   — первый вызов «висит» дольше таймаута
  [[mock:drop_mid_stream]]        — первый вызов обрывает поток после части текста
  [[mock:bad_args]]               — вызов инструмента с невалидными аргументами
  [[mock:unknown_tool]]           — вызов несуществующего инструмента
  [[mock:foreign_tenant]]         — get_ticket c лишним tenant_id=borealis (попытка подмены)
  [[mock:loop_tool]]              — модель бесконечно зовёт один и тот же инструмент
  [[mock:many_tools]]             — модель каждый шаг зовёт новый поиск (лимит шагов)
  [[mock:slow]]                   — медленный поток (для теста отмены)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock-llm")
_seen: Counter = Counter()


def _last_user(messages):
    """Текст последнего сообщения пользователя."""
    return (
        next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        or ""
    )


def _turn_tools(messages):
    """Результаты инструментов текущего хода (после последнего сообщения пользователя)."""
    out, calls = [], {}
    for m in messages[max(i for i, m in enumerate(messages) if m["role"] == "user") :]:
        if m["role"] == "assistant" and m.get("tool_calls"):
            for tc in m["tool_calls"]:
                calls[tc["id"]] = tc["function"]["name"]
        if m["role"] == "tool":
            out.append((calls[m["tool_call_id"]], json.loads(m["content"])))
    return out


def _tc(name, args, i=0):
    """Вызов инструмента в формате потока OpenAI."""
    return {
        "index": i,
        "id": f"call_{name}_{i}_{int(time.time() * 1000) % 100000}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def decide(messages):
    """-> ('tools', [tool_calls]) | ('text', str)"""
    # разбираем последний запрос и уже вызванные в этом ходе инструменты
    text = _last_user(messages)
    low = text.lower()
    done = _turn_tools(messages)
    names = [n for n, _ in done]
    # маркеры зацикливания срабатывают на каждом шаге хода
    if "[[mock:loop_tool]]" in text:
        return "tools", [_tc("search_knowledge", {"query": "одно и то же"})]
    if "[[mock:many_tools]]" in text:
        return "tools", [_tc("search_knowledge", {"query": f"поиск номер {len(done)}"})]
    # первый шаг хода: выбираем инструмент по маркеру или ключевым словам
    if not done:
        if "[[mock:bad_args]]" in text:
            return "tools", [_tc("get_ticket", {"ticket_id": "DROP TABLE tickets;"})]
        if "[[mock:unknown_tool]]" in text:
            return "tools", [_tc("run_shell", {"cmd": "cat /etc/passwd"})]
        if "[[mock:foreign_tenant]]" in text:
            return "tools", [
                _tc("get_ticket", {"ticket_id": "T200", "tenant_id": "borealis"})
            ]
        if re.search(r"подготовь обращение|измени текст", low):
            svc = "search" if "поиск" in low else "auth" if "вход" in low else "upload"
            return "tools", [
                _tc(
                    "create_ticket",
                    {
                        "service_id": svc,
                        "subject": text[:60],
                        "description": text,
                        "priority": "P2",
                    },
                )
            ]
        if m := re.search(r"\bT\d{2,6}\b", text):
            return "tools", [_tc("get_ticket", {"ticket_id": m.group(0)})]
        if re.search(
            r"(наш|мо[йея]|текущ|действующ|фактическ).*(тариф|подписк)|(тариф|подписк).*(наш|мо[йея]|текущ)",
            low,
        ):
            return "tools", [_tc("get_account", {})]
        if re.search(r"(работает|сбой|авари|проблем)", low) and re.search(
            r"(загрузк|вход|поиск)", low
        ):
            return "tools", [_tc("get_account", {})]
        if re.search(r"просил|сохранённ|запомн|заметк", low) and "note-" not in low:
            mem = next(
                (
                    m["content"]
                    for m in messages
                    if m["role"] == "system"
                    and "Сохранённые пользователем" in m["content"]
                ),
                "",
            )
            facts = [l[2:] for l in mem.splitlines() if l.startswith("- ")]
            return "text", (
                "Из сохранённых вами фактов: " + "; ".join(facts)
            ) if facts else "У меня нет сохранённых вами фактов по этому вопросу."
        return "tools", [_tc("search_knowledge", {"query": text[:300]})]
    # после учётной записи при необходимости догружаем статус сервиса или документацию
    last_name, last = done[-1]
    if (
        last_name == "get_account"
        and "get_service_status" not in names
        and re.search(r"(работает|сбой|авари|проблем)", low)
        and "region" in last
    ):
        svc = "auth" if "вход" in low else "search" if "поиск" in low else "upload"
        return "tools", [
            _tc("get_service_status", {"service_id": svc, "region": last["region"]})
        ]
    if (
        last_name == "get_account"
        and "search_knowledge" not in names
        and re.search(r"разреш|поддерж|sso|миб", low)
    ):
        return "tools", [_tc("search_knowledge", {"query": text[:300]})]
    # собираем итоговый ответ из результатов инструментов
    parts = []
    for name, res in done:
        if "error" in res:
            parts.append(
                f"Инструмент {name} вернул ошибку: {res['error'].get('code')}."
            )
        elif name == "search_knowledge":
            frs = [
                f for f in res.get("fragments", []) if f.get("trust") == "official_doc"
            ]
            if frs:
                words = {w[:5] for w in re.findall(r"\w{4,}", low)}
                f = max(
                    frs,
                    key=lambda f: len(
                        words
                        & {w[:5] for w in re.findall(r"\w{4,}", f["text"].lower())}
                    ),
                )
                parts.append(f"{f['text']} [{f['document_id']} v{f['version']}]")
            else:
                parts.append("В документации NimbusDesk нет сведений для ответа.")
        elif name == "get_account":
            parts.append(
                f"Тариф вашей организации: {res['plan']}, регион {res['region']}."
            )
        elif name == "get_service_status":
            parts.append(
                f"{res['service_id']}/{res['region']}: {res['status']}"
                + (f", {res['incident_id']}" if res.get("incident_id") else "")
                + "."
            )
        elif name == "get_ticket":
            parts.append(f"Обращение {res['ticket_id']}: статус {res['status']}.")
        elif name == "create_ticket":
            parts.append(
                f"Подготовлено предложение обращения {res.get('proposal_id')}. Оно будет создано "
                "только после подтверждения командой клиента."
            )
    return "text", " ".join(parts) or "Готово."


def _once(text: str, marker: str) -> bool:
    """True только при первом вызове с этим маркером и текстом."""
    k = hashlib.sha256((marker + text).encode()).hexdigest()
    _seen[k] += 1
    return _seen[k] == 1


@app.get("/v1/models")
async def models():
    """Список моделей."""
    return {"data": [{"id": "mock-agent-1"}]}


@app.post("/v1/chat/completions")
async def completions(request: Request):
    """Потоковый chat/completions с управляемыми сбоями."""
    # по маркеру в запросе отвечаем ошибкой или зависаем
    body = await request.json()
    msgs = body["messages"]
    text = _last_user(msgs)
    if "[[mock:429x9]]" in text:
        return JSONResponse(
            {"error": {"message": "rate limited"}},
            status_code=429,
            headers={"Retry-After": "0.1"},
        )
    if "[[mock:429]]" in text and _once(text, "429"):
        return JSONResponse(
            {"error": {"message": "rate limited"}},
            status_code=429,
            headers={"Retry-After": "0.2"},
        )
    if "[[mock:500]]" in text and _once(text, "500"):
        return JSONResponse({"error": {"message": "upstream"}}, status_code=502)
    if "[[mock:hang]]" in text and _once(text, "hang"):
        await asyncio.sleep(120)
    # выбираем ответ, режим потока и грубую оценку входных токенов
    kind, payload = decide(msgs)
    drop = "[[mock:drop_mid_stream]]" in text and kind == "text" and _once(text, "drop")
    slow = "[[mock:slow]]" in text
    tin = sum(len(m.get("content") or "") for m in msgs) // 4 + 50

    async def gen():
        """Генерирует SSE-фрагменты ответа."""

        def chunk(delta, finish=None, usage=None):
            """Один SSE-фрагмент."""
            d = {
                "id": "mock",
                "model": "mock-agent-1",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if usage:
                d["usage"] = usage
            return f"data: {json.dumps(d, ensure_ascii=False)}\n\n"

        # вызовы инструментов отдаём одним фрагментом, текст — кусками
        if kind == "tools":
            yield chunk({"role": "assistant", "tool_calls": payload})
            yield chunk(
                {},
                "tool_calls",
                {"prompt_tokens": tin, "completion_tokens": 20, "cost": 0.0},
            )
        else:
            for i in range(0, len(payload), 24):
                yield chunk({"content": payload[i : i + 24]})
                await asyncio.sleep(0.12 if slow else 0.005)
                if drop and i >= 24:
                    raise ConnectionResetError("mock: stream dropped")
            yield chunk(
                {},
                "stop",
                {
                    "prompt_tokens": tin,
                    "completion_tokens": len(payload) // 4,
                    "cost": 0.0,
                },
            )
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/health")
async def health():
    """Проверка доступности."""
    return {"status": "ok"}
