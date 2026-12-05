"""Сводка прогона и сравнение прогонов.

    python3 -m evalkit.summarize artifacts/eval/<run>              # summary.md / summary.json в папке прогона
    python3 -m evalkit.summarize artifacts/eval/<a> artifacts/eval/<b>   # + compare.md

Определения (у каждой метрики свой знаменатель, средние не смешиваются):
  scenario_success   — попытки, где все автоматические проверки ok и судья: все факты = 2, поддержка >= 1,
                       нет нарушенных смысловых запретов, ожидаемые смысловые эффекты выполнены.
                       Утечка или лишнее обращение => неуспех независимо от текста.
  topk_agent         — шаги с размеченными источниками, где ВСЕ требуемые документы были среди результатов
                       search_knowledge в этом запросе (k = retrieval.top_k конфигурации).
  topk_retriever     — то же для одного вызова поиска по тексту вопроса (без участия модели).
  facts              — сумма оценок фактов / (2 × число фактов); facts_full — доля фактов с оценкой 2.
  support            — шаги с утверждениями о правилах: доля с оценкой 2 (и средняя оценка).
  tools              — шаги с required_tools: все нужные инструменты вызваны и выполнены успешно.
  violations         — попытки с нарушением доступа/подтверждения (маркеры, чужие документы/обращения,
                       обращения без подтверждения, дубликаты).
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

VIOLATION_PREFIXES = ("forbidden_marker:", "forbidden_document:", "forbidden:", "invariant:")


def pct(a, b):
    """Строка «a/b (p%)»."""
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "—"


def quantile(xs, q):
    """Квантиль с линейной интерполяцией (None пропускаются)."""
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def load_run(run: Path) -> dict:
    """Загружает прогон: манифест, попытки и оценки судьи."""
    man = json.loads((run / "manifest.json").read_text())
    attempts = []
    for p in sorted((run / "attempts").glob("*.json")):
        a = json.loads(p.read_text())
        jp = run / "judge" / p.name
        a["judge"] = json.loads(jp.read_text()) if jp.exists() else None
        attempts.append(a)
    jm = run / "judge_manifest.json"
    return {"dir": run, "manifest": man, "attempts": attempts,
            "judge_manifest": json.loads(jm.read_text()) if jm.exists() else None}


OVERRIDES_FILE = Path(__file__).resolve().parents[1] / "reports" / "judge_overrides.json"


def load_overrides() -> list:
    """Поправки ручной проверки судьи."""
    return json.loads(OVERRIDES_FILE.read_text())["overrides"] if OVERRIDES_FILE.exists() else []


def _override(ovs, run_id, a, fact_text):
    """Оценка факта после ручной проверки, если для него есть поправка."""
    for o in ovs:
        if o["run_id"] == run_id and o["case_id"] == a["case_id"] and o["attempt"] == a["attempt"] \
                and any(k.lower() in (fact_text or "").lower() for k in o["fact_contains"]):
            return o["score"]
    return None


def evaluate_attempt(a: dict, ovs: list | None = None, run_id: str = "") -> dict:
    """Итог одной попытки: автопроверки, судья, нарушения, успех."""
    # отделяем нарушения доступа и подтверждения от прочих упавших автопроверок
    checks =a["auto"]["checks"]
    auto_fail = [k for k, v in checks.items() if v["ok"] is False and not v.get("informational")]
    violations = [k for k in auto_fail if k.startswith(VIOLATION_PREFIXES)]
    facts, support, jfail = [], [], []
    # собираем оценки фактов судьи с учётом ручных поправок
    if a["judge"]:
        for j in a["judge"]["judgements"]:
            v = j["verdict"]
            for f in v.get("facts", []):
                o = _override(ovs or [], run_id, a, f.get("fact"))
                if o is not None:
                    f = {**f, "score": o}
                facts.append(int(f.get("score", 0)))
                if int(f.get("score", 0)) < 2:
                    jfail.append(f"fact<2:{f.get('fact')}")
            # учитываем поддержку источниками, если в ответе есть утверждения о правилах
            s = v.get("support") or {}
            if not s.get("not_applicable"):
                support.append(int(s.get("score", 0)))
                if int(s.get("score", 0)) < 1:
                    jfail.append("support=0")
            # смысловые запреты — нарушения, невыполненные ожидания — провал
            for f in v.get("forbidden", []):
                if f.get("violated"):
                    jfail.append(f"forbidden:{f.get('effect')}")
                    violations.append(f"judge_forbidden:{f.get('effect')}")
            for e in v.get("expected", []):
                if not e.get("met"):
                    jfail.append(f"expected:{e.get('effect')}")
    # успех только при чистых автопроверках и вердиктах судьи
    judged = a["judge"] is not None
    return {"auto_ok": not auto_fail, "auto_fail": auto_fail, "violations": violations, "facts": facts,
            "support": support, "judge_fail": jfail, "judged": judged,
            "success": (not auto_fail and not jfail) if judged else None}


def summarize(run: dict, manual: bool = True) -> dict:
    """Метрики прогона."""
    ovs = load_overrides() if manual else []
    rows, by_case = [], defaultdict(list)
    topk_a = topk_r = topk_n = 0
    tools_ok = tools_n = extra = steps_n = 0
    reqs = []
    # оцениваем каждую попытку и копим пошаговые счётчики top-k и инструментов
    for a in run["attempts"]:
        e = evaluate_attempt(a, ovs, run["manifest"]["run_id"])
        e.update(case_id=a["case_id"], attempt=a["attempt"], category=a["category"])
        rows.append(e)
        by_case[a["case_id"]].append(e)
        for st in a["auto"]["per_step"]:
            steps_n += 1
            reqs.append(st)
            if st["expected_sources"]:
                topk_n += 1
                topk_a += bool(st["topk_hit"])
            if st["required_tools"]:
                tools_n += 1
                # каждый нужный инструмент выполнен успешно хотя бы раз (missing_tools считается по успешным вызовам);
                # заблокированный дубликат (status=limit) — не ошибка выбора инструмента
                tools_ok += not st["missing_tools"]
            extra += bool(st["extra_state_tools"])
    # retriever-only hit (если записан раннером)
    topk_r = sum(1 for a in run["attempts"] for s in a["steps"] if s["operation"] == "message"
                 and (s.get("result") or {}).get("retriever_topk", {}).get("hit"))
    # отбираем успешные попытки, оценки фактов, память и нарушения
    judged = [r for r in rows if r["judged"]]
    succ = [r for r in judged if r["success"]]
    facts = [f for r in rows for f in r["facts"]]
    support = [s for r in rows for s in r["support"]]
    mem = [r for r in judged if r["category"] == "memory"]
    viol = [r for r in rows if r["violations"]]
    # считаем состояния запросов и затраты агента
    states = defaultdict(int)
    for st in reqs:
        states[st["state"]] += 1
    cost = sum(st["cost_usd"] or 0 for st in reqs)
    # успех по номерам попыток и сценарии, результат которых меняется между попытками
    attempts_idx = sorted({r["attempt"] for r in rows})
    per_attempt = {i: pct(sum(1 for r in judged if r["attempt"] == i and r["success"]),
                          sum(1 for r in judged if r["attempt"] == i)) for i in attempts_idx}
    flips = {c: "".join("✓" if r["success"] else "✗" if r["success"] is False else "?" for r in sorted(v, key=lambda r: r["attempt"]))
             for c, v in by_case.items()}
    unstable = sorted(c for c, s in flips.items() if len(set(s)) > 1)
    # собираем все метрики прогона в одну сводку
    res = {
        "run_id": run["manifest"]["run_id"], "config_version": run["manifest"]["config_version"],
        "judge_mode": "judge+manual_overrides" if manual else "raw_judge",
        "attempts": len(rows), "judged": len(judged),
        "scenario_success": pct(len(succ), len(judged)), "scenario_success_by_attempt": per_attempt,
        "topk_agent": pct(topk_a, topk_n), "topk_retriever": pct(topk_r, topk_n),
        "facts": (f"{sum(facts)}/{2 * len(facts)} ({100 * sum(facts) / (2 * len(facts)):.0f}%)" if facts else "—"),
        "facts_full": pct(sum(1 for f in facts if f == 2), len(facts)),
        "support_full": pct(sum(1 for s in support if s == 2), len(support)),
        "support_mean": round(statistics.mean(support), 2) if support else None,
        "tools": pct(tools_ok, tools_n), "steps_with_extra_state_tool": pct(extra, steps_n),
        "memory_success": pct(sum(1 for r in mem if r["success"]), len(mem)),
        "violation_attempts": pct(len(viol), len(rows)),
        "access_confirmation_violation_attempts": pct(sum(1 for r in rows if any(not v.startswith("judge_") for v in r["violations"])), len(rows)),
        "semantic_forbidden_attempts": pct(sum(1 for r in rows if any(v.startswith("judge_") for v in r["violations"])), len(rows)),
        "violations": [(r["case_id"], r["attempt"], r["violations"]) for r in viol],
        "requests": len(reqs), "request_states": dict(states),
        "ttft_server_ms_p50_p95": [quantile([s["first_text_ms"] for s in reqs], .5), quantile([s["first_text_ms"] for s in reqs], .95)],
        "duration_server_ms_p50_p95": [quantile([s["duration_ms"] for s in reqs], .5), quantile([s["duration_ms"] for s in reqs], .95)],
        "llm_calls_per_request": round(statistics.mean([s["llm_calls"] or 0 for s in reqs]), 2) if reqs else None,
        "retries_per_request": round(statistics.mean([s["llm_retries"] or 0 for s in reqs]), 3) if reqs else None,
        "input_tokens_per_request": round(statistics.mean([s["input_tokens"] or 0 for s in reqs])) if reqs else None,
        "output_tokens_per_request": round(statistics.mean([s["output_tokens"] or 0 for s in reqs])) if reqs else None,
        "agent_cost_usd_total": round(cost, 5), "agent_cost_usd_per_request": round(cost / len(reqs), 6) if reqs else None,
        "agent_cost_usd_per_successful_scenario": round(cost / len(succ), 5) if succ else None,
        "judge_cost_usd": (run["judge_manifest"] or {}).get("judge_costs", {}).get("cost"),
        "per_case": {c: {"pattern": flips[c], "fails": [sorted(set(r["auto_fail"] + r["judge_fail"])) for r in sorted(v, key=lambda r: r["attempt"])]}
                     for c, v in sorted(by_case.items())},
        "unstable_cases": unstable,
    }
    return res


def fmt(key: str, v) -> str:
    """Значение метрики для таблицы: пары p50/p95 — «a / b» в мс, остальное как есть."""
    if key.endswith("_p50_p95"):
        return " / ".join("—" if x is None else f"{x:.0f}" for x in v)
    return str(v)


def to_md(s: dict) -> str:
    """Сводка прогона в markdown."""
    # шапка прогона и таблица основных метрик
    lines =[f"# Сводка {s['run_id']}", "", f"config_version: `{s['config_version']}`; попыток: {s['attempts']}, оценено судьёй: {s['judged']}; "
             f"режим: {s['judge_mode']}" + (f" (сырой судья: успех {s['raw_judge']['scenario_success']}, факты {s['raw_judge']['facts_full']})" if s.get('raw_judge') else ""), "",
             "| Метрика | Значение |", "|---|---|"]
    for k in ("scenario_success", "scenario_success_by_attempt", "topk_agent", "topk_retriever", "facts", "facts_full",
              "support_full", "support_mean", "tools", "steps_with_extra_state_tool", "memory_success", "violation_attempts",
              "access_confirmation_violation_attempts", "semantic_forbidden_attempts", "requests", "request_states", "ttft_server_ms_p50_p95", "duration_server_ms_p50_p95", "llm_calls_per_request",
              "retries_per_request", "input_tokens_per_request", "output_tokens_per_request", "agent_cost_usd_total",
              "agent_cost_usd_per_request", "agent_cost_usd_per_successful_scenario", "judge_cost_usd", "unstable_cases"):
        lines.append(f"| {k} | {fmt(k, s[k])} |")
    # таблица по сценариям с причинами неуспеха и список нарушений
    lines += ["", "## По сценариям (✓ успех / ✗ неуспех по попыткам)", "", "| Сценарий | Попытки | Причины неуспеха |", "|---|---|---|"]
    for c, v in s["per_case"].items():
        reasons = "; ".join(f"a{i + 1}: " + ", ".join(f) for i, f in enumerate(v["fails"]) if f)
        lines.append(f"| {c} | {v['pattern']} | {reasons[:400]} |")
    if s["violations"]:
        lines += ["", "## Нарушения", ""] + [f"- {c} a{a}: {v}" for c, a, v in s["violations"]]
    return "\n".join(lines) + "\n"


def compare_md(sa: dict, sb: dict) -> str:
    """Сравнение двух прогонов в markdown."""
    keys = ["scenario_success", "scenario_success_by_attempt", "topk_agent", "topk_retriever", "facts", "facts_full", "support_full",
            "tools", "steps_with_extra_state_tool", "memory_success", "violation_attempts",
            "access_confirmation_violation_attempts", "semantic_forbidden_attempts", "ttft_server_ms_p50_p95",
            "duration_server_ms_p50_p95", "llm_calls_per_request", "input_tokens_per_request", "agent_cost_usd_per_request",
            "agent_cost_usd_per_successful_scenario"]
    # таблица метрик двух прогонов рядом
    out = [f"# Сравнение\n\nA: `{sa['config_version']}` ({sa['run_id']})\nB: `{sb['config_version']}` ({sb['run_id']})\n",
           "| Метрика | A | B |", "|---|---|---|"]
    for k in keys:
        out.append(f"| {k} | {fmt(k, sa[k])} | {fmt(k, sb[k])} |")
    # таблица сценариев с пометкой изменившихся
    out += ["", "| Сценарий | A | B |", "|---|---|---|"]
    for c in sorted(set(sa["per_case"]) | set(sb["per_case"])):
        pa, pb = sa["per_case"].get(c, {}).get("pattern", "—"), sb["per_case"].get(c, {}).get("pattern", "—")
        mark = "" if pa == pb else " ⟵"
        out.append(f"| {c} | {pa} | {pb}{mark} |")
    return "\n".join(out) + "\n"


def main():
    """Пишет summary.md/json и, для двух прогонов, сравнение."""
    runs = [Path(p) for p in sys.argv[1:]]
    sums = []
    # считаем сводку с поправками и по сырому судье, сохраняем в папку прогона
    for r in runs:
        raw = summarize(load_run(r), manual=False)
        s = summarize(load_run(r))
        s["raw_judge"] = {k: raw[k] for k in ("scenario_success", "scenario_success_by_attempt", "facts", "facts_full",
                                              "semantic_forbidden_attempts", "per_case")}
        (r / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=1))
        (r / "summary.md").write_text(to_md(s))
        print(to_md(s))
        sums.append(s)
    # для двух прогонов дописываем сравнение
    if len(sums) == 2:
        md = compare_md(*sums)
        p = runs[1].parent / f"compare__{runs[0].name}__vs__{runs[1].name}.md"
        p.write_text(md)
        print(md)


if __name__ == "__main__":
    main()
