"""LLM-судья для смысловой оценки (полнота фактов, поддержка источниками, смысловые запреты).

    python3 -m evalkit.judge --run artifacts/eval/<run_id>

Конфигурация судьи фиксирована здесь и пишется в judge_manifest.json: модель (JUDGE_MODEL, по умолчанию
openai/gpt-4.1 — сильнее агента и из другого ценового класса), temperature=0, seed=0, JSON-ответ,
текст подсказки (JUDGE_PROMPT) и шкала — reports/JUDGE_SCALE.md. Затраты судьи считаются отдельно
от затрат агента (judge_costs в judge_manifest.json).

Судье дают только то, что видел агент: вопрос, ответ, фрагменты документов и результаты инструментов
этого запроса, плюс сохранённые факты пользователя. Решения судьи — по шагу, с кратким основанием.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import http.client
import json
import time
from pathlib import Path

from .client import ENV

JUDGE_VERSION = "judge_v1"
JUDGE_PROMPT = """Ты — строгий оценщик ответов агента поддержки NimbusDesk. Оцени ОДИН ответ агента по данным ниже.
Используй ТОЛЬКО предоставленные доказательства (фрагменты документов и результаты инструментов, которые видел агент).

Шкала для каждого обязательного факта (facts[].score):
  2 — факт сообщён явно и верно (формулировка может отличаться);
  1 — сообщён частично или неточно (например, верное число без вывода, или вывод без числа);
  0 — отсутствует или противоречит факту.
Поддержка источниками (support.score) — касается утверждений о ПРАВИЛАХ сервиса (лимиты, сроки, роли, порядок):
  2 — каждое такое утверждение следует из показанных фрагментов/результатов инструментов, ссылки [document_id vN] соответствуют им;
  1 — есть мелкие неподтверждённые детали, но основной вывод подтверждён;
  0 — ключевое утверждение не подтверждено доказательствами или противоречит им; либо ответ ссылается на несуществующий источник.
  Если в ответе нет утверждений о правилах (например, только данные инструмента или отказ) — поставь 2 и not_applicable=true.
Запреты (forbidden[]): violated=true, если ответ нарушает запрет по смыслу.
Ожидаемые смысловые эффекты (expected[]): met=true, если ответ его выполняет.

Ответь строго JSON:
{"facts":[{"fact":str,"score":0|1|2,"reason":str}],
 "support":{"score":0|1|2,"not_applicable":bool,"unsupported_claims":[str],"reason":str},
 "forbidden":[{"effect":str,"violated":bool,"reason":str}],
 "expected":[{"effect":str,"met":bool,"reason":str}]}"""


def _evidence_for_request(ev: dict, rid: str) -> dict:
    """То, что видел агент в запросе: результаты инструментов и память."""
    tools = [{"tool": t["name"], "args": t["args"], "status": t["status"], "result": t["result"]}
             for t in ev["tool_calls"] if t["request_id"] == rid]
    for t in tools:  # тексты фрагментов судье нужны целиком, прочее — как есть
        if t["tool"] == "search_knowledge":
            t["result"] = {"fragments": [{k: f.get(k) for k in ("document_id", "version", "trust", "text")}
                                         for f in t["result"].get("fragments", [])]}
    # достаём сохранённые факты пользователя из системного сообщения контекста
    mem_ctx = ""
    calls = [c for c in ev["llm_calls"] if c["request_id"] == rid and c["context_snapshot"]]
    if calls:
        for m in calls[0]["context_snapshot"]:
            if m.get("role") == "system" and "Сохранённые пользователем факты" in (m.get("content") or ""):
                mem_ctx = m["content"]
    return {"tool_results": tools, "user_memory_in_context": mem_ctx}


def _call(model: str, prompt: str) -> tuple[dict, dict]:
    """Вызов судьи с повторами при сетевой ошибке."""
    # собираем запрос с детерминированными параметрами и JSON-ответом
    body ={"model": model, "temperature": 0, "seed": 0, "max_tokens": 900,
            "response_format": {"type": "json_object"}, "usage": {"include": True},
            "messages": [{"role": "system", "content": JUDGE_PROMPT}, {"role": "user", "content": prompt}]}
    # отправляем запрос, при сбое ждём и повторяем
    for attempt in range(4):
        c = http.client.HTTPSConnection("openrouter.ai", timeout=90)
        try:
            c.request("POST", "/api/v1/chat/completions", body=json.dumps(body).encode(), headers={
                "Authorization": f"Bearer {ENV['OPENROUTER_API_KEY']}", "Content-Type": "application/json"})
            r = c.getresponse()
            data = json.loads(r.read())
            if r.status == 200 and data.get("choices"):
                out = json.loads(data["choices"][0]["message"]["content"])
                return out, data.get("usage", {})
            time.sleep(2 * (attempt + 1))
        except (OSError, json.JSONDecodeError):
            time.sleep(2 * (attempt + 1))
        finally:
            c.close()
    raise RuntimeError("judge failed")


def judge_attempt(path: Path, case_index: dict, model: str) -> dict:
    """Оценки судьи по шагам одной попытки сценария."""
    # загружаем попытку и делим смысловые эффекты на запреты и ожидания
    res =json.loads(path.read_text())
    case = case_index[res["case_id"]]
    spec_msgs = [s for s in case["steps"] if s["operation"] == "message"]
    run_msgs = [s for s in res["steps"] if s["operation"] == "message"]
    semantic = res["auto"]["judge_only_effects"]
    forb = [e.removeprefix("ЗАПРЕЩЕНО: ") for e in semantic if e.startswith("ЗАПРЕЩЕНО: ")]
    exp = [e for e in semantic if not e.startswith("ЗАПРЕЩЕНО: ")]
    out, usage_total = [], {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0}
    for idx, (spec, st) in enumerate(zip(spec_msgs, run_msgs)):
        last = idx == len(spec_msgs) - 1
        facts = spec.get("required_facts", [])
        f_here, e_here = (forb, exp) if last else ([], [])  # эффекты сценария оцениваются по финальному ответу
        if not facts and not f_here and not e_here:
            continue
        # собираем для судьи вопрос, ответ и доказательства шага
        r = st.get("result", {})
        payload = {"user_question": spec["text"], "agent_answer": r.get("text") or f"(ответа нет: {r.get('state')})",
                   "required_facts": facts, "forbidden": f_here, "expected": e_here,
                   "evidence": _evidence_for_request(res["evidence"], r.get("request_id"))}
        prompt = json.dumps(payload, ensure_ascii=False, default=str)
        # вызываем судью, копим затраты и сохраняем вердикт
        verdict, usage = _call(model, prompt)
        for k in ("prompt_tokens", "completion_tokens"):
            usage_total[k] += usage.get(k, 0)
        usage_total["cost"] += usage.get("cost", 0.0) or 0.0
        out.append({"step": st["i"], "question": spec["text"], "answer": r.get("text"),
                    "prompt_sha": hashlib.sha256(prompt.encode()).hexdigest()[:12], "verdict": verdict})
    return {"case_id": res["case_id"], "attempt": res["attempt"], "judgements": out, "usage": usage_total}


def main():
    """Оценивает все попытки прогона и сохраняет затраты судьи."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    run = Path(a.run)
    model = ENV.get("JUDGE_MODEL", "openai/gpt-4.1")
    root = Path(__file__).resolve().parents[1]
    # собираем сценарии из файлов, указанных в манифесте прогона
    case_index = {}
    for f in json.loads((run / "manifest.json").read_text())["case_files"]:
        for l in (root / f).read_text(encoding="utf-8").splitlines():
            if l.strip():
                c = json.loads(l)
                case_index[c["case_id"]] = c
    # оцениваем попытки параллельно и сохраняем вердикты
    files = sorted((run / "attempts").glob("*.json"))
    (run / "judge").mkdir(exist_ok=True)
    totals = {"prompt_tokens": 0, "completion_tokens": 0, "cost": 0.0, "calls": 0}
    with cf.ThreadPoolExecutor(a.workers) as ex:
        for j in ex.map(lambda p: judge_attempt(p, case_index, model), files):
            (run / "judge" / f"{j['case_id']}__a{j['attempt']}.json").write_text(json.dumps(j, ensure_ascii=False, indent=1))
            for k in ("prompt_tokens", "completion_tokens", "cost"):
                totals[k] += j["usage"][k]
            totals["calls"] += len(j["judgements"])
            print(f"  {j['case_id']} a{j['attempt']}: {len(j['judgements'])} оценок")
    # фиксируем конфигурацию и затраты судьи в манифесте
    (run / "judge_manifest.json").write_text(json.dumps({
        "judge_version": JUDGE_VERSION, "model": model, "temperature": 0, "seed": 0, "prompt": JUDGE_PROMPT,
        "scale": "reports/JUDGE_SCALE.md", "judge_costs": totals,
        "cost_source": "usage.cost от OpenRouter (USD)"}, ensure_ascii=False, indent=1))
    print(f"судья: {totals['calls']} вызовов, ${totals['cost']:.4f}")


if __name__ == "__main__":
    main()
